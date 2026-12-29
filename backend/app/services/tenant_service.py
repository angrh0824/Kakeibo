"""Firestore-backed account approval, household membership and platform administration."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import hashlib
import logging
import re
import threading
import time
import uuid
from typing import Any, Dict, List, Optional, Tuple, TYPE_CHECKING

from fastapi import HTTPException
from google.cloud import firestore
from google.cloud.firestore_v1.field_path import FieldPath

from app.config import settings

if TYPE_CHECKING:
    from app.auth import AuthenticatedUser

logger = logging.getLogger(__name__)
USERS = "platform_users"
SIGNUP_REQUESTS = "signup_requests"
HOUSEHOLDS = "households"
INVITATIONS = "household_invitations"
# APIを呼ぶたびに最終ログイン日時を書き込むと遅く高くなるため、間隔をあけて記録する。
LOGIN_RECORD_INTERVAL = timedelta(hours=1)
# 家計簿の名前はほとんど変わらない。APIを呼ぶたびに読み直さず、しばらく手元に保持する。
# 誰がどの家計簿を使えるか（権限）は利用者の情報から毎回読むので、ここには保持しない。
HOUSEHOLD_CACHE_TTL_SECONDS = 300.0
HOUSEHOLD_CACHE_MAX_ITEMS = 5000
# 1つの家計簿で、返事待ちのまま置いておける招待の数。メンバー一覧を開くたびに返事待ちの招待を読むので、
# 際限なく増やせないようにする。
MAX_PENDING_INVITATIONS = 20
# 1人の利用者に届いている未処理の招待を読み込む上限。
MAX_INCOMING_INVITATIONS = 50
_client: Optional[firestore.Client] = None
_client_lock = threading.Lock()
_household_cache: Dict[str, Tuple[float, Dict[str, str]]] = {}
_household_cache_lock = threading.Lock()


class TenantStorageError(RuntimeError):
    """Raised when account or household metadata cannot be accessed."""


def _run_in_transaction(client: firestore.Client, work: Any) -> Any:
    @firestore.transactional
    def apply(transaction: Any) -> Any:
        return work(transaction)

    return apply(client.transaction())


def _preferred_household_id(memberships: Dict[str, str], exclude: str = "") -> str:
    """メンバー解除・脱退後の切り替え先。オーナーの家計簿があれば優先する。"""
    candidates = [(hid, role) for hid, role in memberships.items() if hid != exclude]
    for hid, role in candidates:
        if role == "owner":
            return hid
    return candidates[0][0] if candidates else ""


def _firestore_client() -> firestore.Client:
    global _client
    if _client is None:
        with _client_lock:
            if _client is None:
                try:
                    _client = firestore.Client(database=settings.FIRESTORE_DATABASE)
                except Exception as exc:
                    raise TenantStorageError("利用者データベースへ接続できませんでした。") from exc
    return _client


def _email_set(raw: str) -> set[str]:
    return {value.strip().lower() for value in raw.split(",") if value.strip()}


def platform_admin_emails() -> set[str]:
    configured = _email_set(settings.PLATFORM_ADMIN_EMAILS)
    if configured:
        return configured
    for value in settings.ALLOWED_USER_EMAILS.split(","):
        normalized = value.strip().lower()
        if normalized:
            return {normalized}
    return set()


def legacy_family_emails() -> set[str]:
    return _email_set(settings.ALLOWED_USER_EMAILS)


def _json_value(value: Any) -> Any:
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, dict):
        return {key: _json_value(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_json_value(item) for item in value]
    return value


def _new_household_id(prefix: str = "home") -> str:
    return f"{prefix}-{uuid.uuid4().hex[:20]}"


def legacy_household_id() -> str:
    value = re.sub(r"[^a-zA-Z0-9_-]", "-", settings.LEGACY_HOUSEHOLD_ID.strip())
    return value.strip("-") or "family-main"


def _audit_identity(identity: "AuthenticatedUser") -> Dict[str, str]:
    return {
        "subject": identity.subject,
        "email": identity.email,
        "name": identity.name or identity.email,
    }


def clear_household_cache(household_id: str = "") -> None:
    with _household_cache_lock:
        if household_id:
            _household_cache.pop(household_id, None)
        else:
            _household_cache.clear()


def _household_meta(client: firestore.Client, household_id: str) -> Optional[Dict[str, str]]:
    """Name and owner of a household, or None when the household does not exist."""
    now = time.monotonic()
    with _household_cache_lock:
        cached = _household_cache.get(household_id)
        if cached is not None and cached[0] > now:
            return dict(cached[1])
    snapshot = client.collection(HOUSEHOLDS).document(household_id).get()
    if not snapshot.exists:
        # 「存在しない」は保持しない（作成直後の家計簿が見えない時間を作らないため）。
        return None
    data = snapshot.to_dict() or {}
    meta = {
        "name": str(data.get("name") or "家計簿"),
        "owner_subject": str(data.get("owner_subject") or ""),
    }
    with _household_cache_lock:
        if len(_household_cache) >= HOUSEHOLD_CACHE_MAX_ITEMS:
            _household_cache.clear()
        _household_cache[household_id] = (now + HOUSEHOLD_CACHE_TTL_SECONDS, meta)
    return dict(meta)


def _create_household(client: firestore.Client, household_id: str, name: str, owner: "AuthenticatedUser") -> None:
    client.collection(HOUSEHOLDS).document(household_id).set({
        "name": name,
        "owner_subject": owner.subject,
        "owner_email": owner.email,
        "created_at": firestore.SERVER_TIMESTAMP,
        "updated_at": firestore.SERVER_TIMESTAMP,
    })
    clear_household_cache(household_id)


def _ensure_legacy_user(identity: "AuthenticatedUser", is_admin: bool) -> None:
    client = _firestore_client()
    household_id = legacy_household_id()
    household_ref = client.collection(HOUSEHOLDS).document(household_id)
    household = household_ref.get()
    if not household.exists:
        _create_household(client, household_id, settings.LEGACY_HOUSEHOLD_NAME, identity)
    elif is_admin:
        household_ref.set({
            "owner_subject": identity.subject,
            "owner_email": identity.email,
            "updated_at": firestore.SERVER_TIMESTAMP,
        }, merge=True)
        clear_household_cache(household_id)
    client.collection(USERS).document(identity.subject).set({
        **_audit_identity(identity),
        "picture": identity.picture,
        "status": "active",
        "is_admin": is_admin,
        "default_household_id": household_id,
        "memberships": {household_id: "owner" if is_admin else "member"},
        "approved_at": firestore.SERVER_TIMESTAMP,
        "updated_at": firestore.SERVER_TIMESTAMP,
    }, merge=True)


# 承認待ちの人がアクセスするたびに申請を書き直すと、書き込みが際限なく増える。この間隔に1回までにする。
PENDING_REFRESH_SECONDS = 3600.0
PENDING_REFRESH_MAX_ITEMS = 5000
_pending_refreshed_at: Dict[str, float] = {}
_pending_refresh_lock = threading.Lock()


def _should_refresh_pending_request(subject: str) -> bool:
    now = time.monotonic()
    with _pending_refresh_lock:
        last = _pending_refreshed_at.get(subject)
        if last is not None and now - last < PENDING_REFRESH_SECONDS:
            return False
        if len(_pending_refreshed_at) >= PENDING_REFRESH_MAX_ITEMS:
            _pending_refreshed_at.clear()
        _pending_refreshed_at[subject] = now
        return True


def _create_signup_request(identity: "AuthenticatedUser") -> None:
    client = _firestore_client()
    client.collection(USERS).document(identity.subject).set({
        **_audit_identity(identity),
        "picture": identity.picture,
        "status": "pending",
        "is_admin": False,
        "memberships": {},
        "created_at": firestore.SERVER_TIMESTAMP,
        "updated_at": firestore.SERVER_TIMESTAMP,
    }, merge=True)
    client.collection(SIGNUP_REQUESTS).document(identity.subject).set({
        **_audit_identity(identity),
        "picture": identity.picture,
        "status": "pending",
        "requested_at": firestore.SERVER_TIMESTAMP,
        "updated_at": firestore.SERVER_TIMESTAMP,
    }, merge=True)
    logger.warning("KAKEIBO_SIGNUP_REQUEST email=%s name=%s", identity.email, identity.name or identity.email)


def _load_households(memberships: Dict[str, str]) -> List[Dict[str, Any]]:
    client = _firestore_client()
    households: List[Dict[str, Any]] = []
    for household_id, role in memberships.items():
        meta = _household_meta(client, household_id)
        if meta is None:
            continue
        households.append({
            "id": household_id,
            "name": meta["name"],
            "role": role,
            "owner_subject": meta["owner_subject"],
        })
    return sorted(households, key=lambda item: (item["role"] != "owner", item["name"]))


def authorize_identity(
    identity: "AuthenticatedUser",
    requested_household_id: str = "",
    *,
    allow_household_fallback: bool = True,
) -> "AuthenticatedUser":
    """Resolve a verified Google identity into an active household context."""
    from app.auth import AuthenticatedUser

    if not settings.AUTH_REQUIRED:
        household_id = legacy_household_id()
        return identity.model_copy(update={
            "status": "active",
            "is_admin": True,
            "household_id": household_id,
            "household_name": settings.LEGACY_HOUSEHOLD_NAME,
            "household_role": "owner",
            "households": [{"id": household_id, "name": settings.LEGACY_HOUSEHOLD_NAME, "role": "owner"}],
        })

    try:
        client = _firestore_client()
        user_ref = client.collection(USERS).document(identity.subject)
        snapshot = user_ref.get()
        is_admin_email = identity.email in platform_admin_emails()
        if not snapshot.exists and (identity.email in legacy_family_emails() or is_admin_email):
            _ensure_legacy_user(identity, is_admin_email)
            snapshot = user_ref.get()
        if not snapshot.exists:
            if not settings.ALLOW_SIGNUP_REQUESTS:
                raise HTTPException(status_code=403, detail="新規利用申請は現在受け付けていません。")
            _create_signup_request(identity)
            raise HTTPException(status_code=403, detail={
                "code": "approval_pending",
                "message": "利用申請を受け付けました。管理者の承認後にログインできます。",
            })

        data = snapshot.to_dict() or {}
        account_status = str(data.get("status") or "pending")
        if account_status == "banned":
            raise HTTPException(status_code=403, detail={
                "code": "account_banned",
                "message": "このアカウントは管理者により利用停止されています。",
            })
        if account_status != "active":
            if _should_refresh_pending_request(identity.subject):
                client.collection(SIGNUP_REQUESTS).document(identity.subject).set({
                    **_audit_identity(identity),
                    "picture": identity.picture,
                    "status": "pending",
                    "updated_at": firestore.SERVER_TIMESTAMP,
                }, merge=True)
            raise HTTPException(status_code=403, detail={
                "code": "approval_pending",
                "message": "利用申請は承認待ちです。管理者の承認後にもう一度ログインしてください。",
            })

        memberships = dict(data.get("memberships") or {})
        if not memberships:
            raise HTTPException(status_code=403, detail={
                "code": "no_household",
                "message": "利用できる家計簿がありません。",
            })
        requested_id = requested_household_id.strip()
        if requested_id and requested_id not in memberships:
            if not allow_household_fallback:
                raise HTTPException(status_code=409, detail={
                    "code": "household_access_revoked",
                    "message": "選択中の家計簿は現在利用できません。家計簿を切り替えてからもう一度お試しください。",
                })
        selected_id = requested_id if requested_id in memberships else str(data.get("default_household_id") or "")
        if selected_id not in memberships:
            selected_id = _preferred_household_id(memberships)
        households = _load_households(memberships)
        selected = next((item for item in households if item["id"] == selected_id), None)
        if selected is None:
            if requested_id and not allow_household_fallback:
                raise HTTPException(status_code=409, detail={
                    "code": "household_access_revoked",
                    "message": "選択中の家計簿は現在利用できません。家計簿を切り替えてからもう一度お試しください。",
                })
            if allow_household_fallback and households:
                selected = households[0]
                selected_id = selected["id"]
            else:
                raise HTTPException(status_code=403, detail="選択した家計簿を利用できません。")

        profile = {
            "email": identity.email,
            "name": identity.name or identity.email,
            "picture": identity.picture,
            "is_admin": bool(data.get("is_admin")) or is_admin_email,
        }
        if _needs_login_record(data, profile):
            user_ref.set({
                **profile,
                "last_login_at": firestore.SERVER_TIMESTAMP,
                "updated_at": firestore.SERVER_TIMESTAMP,
            }, merge=True)
        return AuthenticatedUser(
            subject=identity.subject,
            email=identity.email,
            name=identity.name,
            picture=identity.picture,
            status="active",
            is_admin=bool(data.get("is_admin")) or is_admin_email,
            household_id=selected_id,
            household_name=selected["name"],
            household_role=str(memberships[selected_id]),
            households=households,
        )
    except HTTPException:
        raise
    except TenantStorageError:
        raise
    except Exception as exc:
        logger.error("Account authorization failed", exc_info=True)
        raise TenantStorageError("利用者権限を確認できませんでした。") from exc


def _needs_login_record(stored: Dict[str, Any], profile: Dict[str, Any]) -> bool:
    if any(stored.get(key) != value for key, value in profile.items()):
        return True
    last_login = stored.get("last_login_at")
    if not isinstance(last_login, datetime):
        return True
    if last_login.tzinfo is None:
        last_login = last_login.replace(tzinfo=timezone.utc)
    return datetime.now(timezone.utc) - last_login >= LOGIN_RECORD_INTERVAL


def require_household_owner(user: "AuthenticatedUser") -> None:
    if user.household_role != "owner":
        raise HTTPException(status_code=403, detail={
            "code": "owner_required",
            "message": "家計簿オーナーだけが操作できます。",
        })


def require_platform_admin(user: "AuthenticatedUser") -> None:
    if not user.is_admin:
        raise HTTPException(status_code=403, detail={
            "code": "admin_required",
            "message": "管理者だけが操作できます。",
        })


def _household_member_snapshots(client: firestore.Client, household_id: str) -> List[Any]:
    """Users who belong to one household.

    Reads only that household's members. Scanning every user of the platform here would make
    each view of the member list cost more with every new sign-up.
    """
    # 権限は memberships.<家計簿ID> = "owner" / "member" の形で保存している。
    # 家計簿IDにはハイフンが入るので、項目名として正しく引用した形にする。
    try:
        field = FieldPath("memberships", household_id).to_api_repr()
        return list(client.collection(USERS).where(field, ">", "").stream())
    except Exception:
        logger.warning("Member query failed; falling back to reading every user", exc_info=True)
        return list(client.collection(USERS).stream())


def list_household_members(user: "AuthenticatedUser") -> Dict[str, Any]:
    client = _firestore_client()
    members: List[Dict[str, Any]] = []
    for snapshot in _household_member_snapshots(client, user.household_id):
        data = snapshot.to_dict() or {}
        memberships = dict(data.get("memberships") or {})
        if user.household_id not in memberships:
            continue
        members.append({
            "subject": snapshot.id,
            "email": str(data.get("email") or ""),
            "name": str(data.get("name") or data.get("email") or ""),
            "picture": str(data.get("picture") or ""),
            "role": str(memberships[user.household_id]),
            "status": str(data.get("status") or "pending"),
        })
    invitations = [
        {"id": snapshot.id, **_json_value(snapshot.to_dict() or {})}
        for snapshot in _pending_invitation_snapshots(client, user.household_id, MAX_PENDING_INVITATIONS)
    ]
    return {"members": members, "invitations": invitations}


def _pending_invitation_snapshots(client: firestore.Client, household_id: str, limit: int) -> List[Any]:
    """その家計簿の、返事待ちの招待。取り消した招待や参加済みの招待は読まない（たまり続けても、読む量が増えない）。"""
    query = (
        client.collection(INVITATIONS)
        .where("household_id", "==", household_id)
        .where("status", "==", "pending")
        .limit(limit)
    )
    return list(query.stream())


def invite_household_member(email: str, user: "AuthenticatedUser") -> Dict[str, Any]:
    """家計簿への招待を作成する。相手が「参加する」を承認するまでメンバーには追加しない。

    外部アカウントの登録有無や利用停止状態はここで照会しない（メールアドレスからのアカウント推測や
    プロフィール情報の意図しない露出を防ぐため）。
    """
    require_household_owner(user)
    normalized = email.strip().lower()
    if normalized == user.email:
        raise HTTPException(status_code=400, detail="自分自身はすでにこの家計簿のメンバーです。")
    client = _firestore_client()
    for snapshot in _household_member_snapshots(client, user.household_id):
        member_data = snapshot.to_dict() or {}
        memberships = dict(member_data.get("memberships") or {})
        if user.household_id not in memberships:
            continue
        if str(member_data.get("email") or "").strip().lower() == normalized:
            raise HTTPException(status_code=400, detail="このメールアドレスはすでにこの家計簿のメンバーです。")

    invitation_id = hashlib.sha256(f"{user.household_id}:{normalized}".encode("utf-8")).hexdigest()[:32]
    # 返事待ちの招待の数に上限をつける（同じ宛先への招待のやり直しは、新しい招待として数えない）。
    pending = _pending_invitation_snapshots(client, user.household_id, MAX_PENDING_INVITATIONS + 1)
    if len([snapshot for snapshot in pending if snapshot.id != invitation_id]) >= MAX_PENDING_INVITATIONS:
        raise HTTPException(
            status_code=400,
            detail=f"返事待ちの招待は{MAX_PENDING_INVITATIONS}件までです。使わない招待を取り消してから、もう一度お試しください。",
        )

    invitation: Dict[str, Any] = {
        "household_id": user.household_id,
        "household_name": user.household_name,
        "email": normalized,
        "role": "member",
        "status": "pending",
        "invited_by": _audit_identity(user),
        "created_at": firestore.SERVER_TIMESTAMP,
        "updated_at": firestore.SERVER_TIMESTAMP,
    }
    # 再招待時に過去の accepted_at / declined_at / cancelled_at を残さないよう上書きで保存する。
    client.collection(INVITATIONS).document(invitation_id).set(invitation)
    # 保存する時刻はサーバーが入れる。返事には、いまの時刻を入れる（保存用の印は、そのままでは画面へ送れない）。
    now = datetime.now(timezone.utc)
    answer = {key: (now if value is firestore.SERVER_TIMESTAMP else value) for key, value in invitation.items()}
    return {"id": invitation_id, **_json_value(answer)}


def list_incoming_invitations(user: "AuthenticatedUser") -> List[Dict[str, Any]]:
    """ログイン中の利用者宛てに届いている未処理（承認待ち）の招待一覧。"""
    if not settings.AUTH_REQUIRED:
        return []
    client = _firestore_client()
    member_household_ids = {str(item.get("id") or "") for item in user.households}
    if user.household_id:
        member_household_ids.add(user.household_id)
    query = (
        client.collection(INVITATIONS)
        .where("email", "==", user.email)
        .where("status", "==", "pending")
        .limit(MAX_INCOMING_INVITATIONS)
    )
    invitations: List[Dict[str, Any]] = []
    for snapshot in query.stream():
        data = snapshot.to_dict() or {}
        household_id = str(data.get("household_id") or "").strip()
        if not household_id or household_id in member_household_ids:
            continue
        meta = _household_meta(client, household_id)
        if meta is None:
            continue
        invited_by = data.get("invited_by") or {}
        invitations.append({
            "id": snapshot.id,
            "household_id": household_id,
            "household_name": meta["name"],
            "role": "member",
            "status": "pending",
            "invited_by": {
                "name": str(invited_by.get("name") or invited_by.get("email") or ""),
                "email": str(invited_by.get("email") or ""),
            },
            "created_at": _json_value(data.get("created_at")),
        })
    return sorted(invitations, key=lambda item: str(item.get("created_at") or ""), reverse=True)


def accept_invitation(invitation_id: str, user: "AuthenticatedUser") -> Dict[str, Any]:
    """自分宛ての招待を承認し、その家計簿のメンバーとして参加する。"""
    client = _firestore_client()
    invitation_ref = client.collection(INVITATIONS).document(invitation_id)
    user_ref = client.collection(USERS).document(user.subject)

    def work(transaction: Any) -> Dict[str, Any]:
        inv_snap = invitation_ref.get(transaction=transaction)
        if not inv_snap.exists:
            raise HTTPException(status_code=404, detail="招待が見つかりません。")
        inv = inv_snap.to_dict() or {}
        if inv.get("status") != "pending" or str(inv.get("email") or "").strip().lower() != user.email:
            raise HTTPException(status_code=404, detail="有効な招待が見つかりません。")
        target_household_id = str(inv.get("household_id") or "").strip()
        if not target_household_id:
            raise HTTPException(status_code=404, detail="招待元の家計簿が見つかりません。")

        household_ref = client.collection(HOUSEHOLDS).document(target_household_id)
        household_snap = household_ref.get(transaction=transaction)
        user_snap = user_ref.get(transaction=transaction)
        if not household_snap.exists:
            raise HTTPException(status_code=404, detail="招待元の家計簿が見つかりません。")
        if not user_snap.exists:
            raise HTTPException(status_code=403, detail="このアカウントでは参加できません。")
        user_data = user_snap.to_dict() or {}
        if user_data.get("status") != "active":
            raise HTTPException(status_code=403, detail="このアカウントでは参加できません。")

        memberships = dict(user_data.get("memberships") or {})
        existing_role = str(memberships.get(target_household_id) or "")
        next_role = existing_role if existing_role == "owner" else "member"
        if existing_role != "owner":
            transaction.set(user_ref, {
                "memberships": {target_household_id: "member"},
                "updated_at": firestore.SERVER_TIMESTAMP,
            }, merge=True)
        transaction.set(invitation_ref, {
            "status": "accepted",
            "accepted_at": firestore.SERVER_TIMESTAMP,
            "accepted_by": _audit_identity(user),
            "updated_at": firestore.SERVER_TIMESTAMP,
        }, merge=True)
        household_name = str((household_snap.to_dict() or {}).get("name") or inv.get("household_name") or "家計簿")
        return {"id": target_household_id, "name": household_name, "role": next_role}

    return _run_in_transaction(client, work)


def decline_invitation(invitation_id: str, user: "AuthenticatedUser") -> None:
    """自分宛ての招待を辞退する。"""
    client = _firestore_client()
    invitation_ref = client.collection(INVITATIONS).document(invitation_id)

    def work(transaction: Any) -> None:
        inv_snap = invitation_ref.get(transaction=transaction)
        if not inv_snap.exists:
            raise HTTPException(status_code=404, detail="招待が見つかりません。")
        inv = inv_snap.to_dict() or {}
        if inv.get("status") != "pending" or str(inv.get("email") or "").strip().lower() != user.email:
            raise HTTPException(status_code=404, detail="有効な招待が見つかりません。")
        transaction.set(invitation_ref, {
            "status": "declined",
            "declined_at": firestore.SERVER_TIMESTAMP,
            "declined_by": _audit_identity(user),
            "updated_at": firestore.SERVER_TIMESTAMP,
        }, merge=True)

    _run_in_transaction(client, work)


def leave_household(user: "AuthenticatedUser") -> Dict[str, str]:
    """選択中の家計簿から自分自身で脱退する（オーナーや最後の1家計簿からは脱退不可）。"""
    client = _firestore_client()
    user_ref = client.collection(USERS).document(user.subject)
    household_id = user.household_id

    def work(transaction: Any) -> Dict[str, str]:
        snapshot = user_ref.get(transaction=transaction)
        if not snapshot.exists:
            raise HTTPException(status_code=404, detail="利用者情報が見つかりません。")
        data = snapshot.to_dict() or {}
        if data.get("status") != "active":
            raise HTTPException(status_code=403, detail="このアカウントでは操作できません。")
        memberships = dict(data.get("memberships") or {})
        if household_id not in memberships:
            raise HTTPException(status_code=404, detail="この家計簿のメンバーではありません。")
        if memberships.get(household_id) == "owner":
            raise HTTPException(status_code=400, detail="家計簿オーナーはこの家計簿から脱退できません。")
        fallback_id = _preferred_household_id(memberships, exclude=household_id)
        if not fallback_id:
            raise HTTPException(status_code=400, detail="ほかに利用できる家計簿がないため脱退できません。")

        update: Dict[str, Any] = {
            "memberships": {household_id: firestore.DELETE_FIELD},
            "updated_at": firestore.SERVER_TIMESTAMP,
        }
        if data.get("default_household_id") == household_id:
            update["default_household_id"] = fallback_id
        transaction.set(user_ref, update, merge=True)
        return {"left_household_id": household_id, "fallback_household_id": fallback_id}

    return _run_in_transaction(client, work)


def remove_household_member(subject: str, user: "AuthenticatedUser") -> None:
    require_household_owner(user)
    client = _firestore_client()
    ref = client.collection(USERS).document(subject)

    def work(transaction: Any) -> None:
        snapshot = ref.get(transaction=transaction)
        if not snapshot.exists:
            raise HTTPException(status_code=404, detail="メンバーが見つかりません。")
        data = snapshot.to_dict() or {}
        memberships = dict(data.get("memberships") or {})
        if memberships.get(user.household_id) == "owner":
            raise HTTPException(status_code=400, detail="家計簿オーナーは削除できません。")
        if user.household_id not in memberships:
            raise HTTPException(status_code=404, detail="メンバーが見つかりません。")
        # merge=True の書き込みは「渡した項目だけ」を更新する。メンバー一覧から消した結果の一覧を
        # 書き込んでも、消したい家計簿の項目はFirestoreに残ってしまう（アクセス権が消えない）。
        # 消す項目を DELETE_FIELD で明示して、その家計簿の権限だけを確実に削除する。
        next_default = _preferred_household_id(memberships, exclude=user.household_id)
        update: Dict[str, Any] = {
            "memberships": {user.household_id: firestore.DELETE_FIELD},
            "updated_at": firestore.SERVER_TIMESTAMP,
        }
        if data.get("default_household_id") == user.household_id:
            update["default_household_id"] = next_default
        transaction.set(ref, update, merge=True)

    _run_in_transaction(client, work)


def cancel_invitation(invitation_id: str, user: "AuthenticatedUser") -> None:
    require_household_owner(user)
    client = _firestore_client()
    ref = client.collection(INVITATIONS).document(invitation_id)

    def work(transaction: Any) -> None:
        snapshot = ref.get(transaction=transaction)
        data = snapshot.to_dict() or {}
        if not snapshot.exists or data.get("household_id") != user.household_id or data.get("status") != "pending":
            raise HTTPException(status_code=404, detail="取り消せる招待が見つかりません。")
        transaction.set(ref, {
            "status": "cancelled",
            "cancelled_at": firestore.SERVER_TIMESTAMP,
            "updated_at": firestore.SERVER_TIMESTAMP,
        }, merge=True)

    _run_in_transaction(client, work)


def list_signup_requests(user: "AuthenticatedUser") -> List[Dict[str, Any]]:
    require_platform_admin(user)
    requests = []
    query = _firestore_client().collection(SIGNUP_REQUESTS).where("status", "==", "pending")
    for snapshot in query.stream():
        requests.append({"subject": snapshot.id, **_json_value(snapshot.to_dict() or {})})
    return requests


def list_platform_users(user: "AuthenticatedUser") -> List[Dict[str, Any]]:
    require_platform_admin(user)
    users = []
    for snapshot in _firestore_client().collection(USERS).stream():
        data = snapshot.to_dict() or {}
        users.append({
            "subject": snapshot.id,
            "email": str(data.get("email") or ""),
            "name": str(data.get("name") or data.get("email") or ""),
            "status": str(data.get("status") or "pending"),
            "is_admin": bool(data.get("is_admin")),
            "household_count": len(dict(data.get("memberships") or {})),
        })
    return sorted(users, key=lambda item: item["email"])


def approve_signup(subject: str, admin: "AuthenticatedUser") -> Dict[str, Any]:
    require_platform_admin(admin)
    client = _firestore_client()
    user_ref = client.collection(USERS).document(subject)
    signup_ref = client.collection(SIGNUP_REQUESTS).document(subject)
    created_household_id = ""

    def work(transaction: Any) -> Dict[str, Any]:
        nonlocal created_household_id
        snapshot = user_ref.get(transaction=transaction)
        if not snapshot.exists:
            raise HTTPException(status_code=404, detail="利用申請が見つかりません。")
        data = snapshot.to_dict() or {}
        if data.get("status") == "active":
            return {"subject": subject, "email": str(data.get("email") or ""), "status": "active"}
        if data.get("status") == "banned":
            raise HTTPException(status_code=400, detail="BAN中の利用者は先にBAN解除してください。")
        identity_email = str(data.get("email") or "")
        identity_name = str(data.get("name") or identity_email)
        household_id = _new_household_id("personal")
        household_ref = client.collection(HOUSEHOLDS).document(household_id)
        memberships = dict(data.get("memberships") or {})
        memberships[household_id] = "owner"
        # 招待は「本人の参加承認制」のため、ここでは自動追加せず pending のまま残す。
        transaction.set(household_ref, {
            "name": f"{identity_name}の家計簿",
            "owner_subject": subject,
            "owner_email": identity_email,
            "created_at": firestore.SERVER_TIMESTAMP,
            "updated_at": firestore.SERVER_TIMESTAMP,
        })
        transaction.set(user_ref, {
            "status": "active",
            "memberships": memberships,
            "default_household_id": household_id,
            "approved_at": firestore.SERVER_TIMESTAMP,
            "approved_by": _audit_identity(admin),
            "updated_at": firestore.SERVER_TIMESTAMP,
        }, merge=True)
        transaction.set(signup_ref, {
            "status": "approved",
            "approved_at": firestore.SERVER_TIMESTAMP,
            "approved_by": _audit_identity(admin),
            "updated_at": firestore.SERVER_TIMESTAMP,
        }, merge=True)
        created_household_id = household_id
        return {"subject": subject, "email": identity_email, "status": "active"}

    result = _run_in_transaction(client, work)
    if created_household_id:
        clear_household_cache(created_household_id)
    return result


def ban_user(subject: str, admin: "AuthenticatedUser") -> None:
    require_platform_admin(admin)
    if subject == admin.subject:
        raise HTTPException(status_code=400, detail="自分自身を利用停止にはできません。")
    ref = _firestore_client().collection(USERS).document(subject)
    if not ref.get().exists:
        raise HTTPException(status_code=404, detail="利用者が見つかりません。")
    ref.set({
        "status": "banned",
        "banned_at": firestore.SERVER_TIMESTAMP,
        "banned_by": _audit_identity(admin),
        "updated_at": firestore.SERVER_TIMESTAMP,
    }, merge=True)


def unban_user(subject: str, admin: "AuthenticatedUser") -> None:
    require_platform_admin(admin)
    ref = _firestore_client().collection(USERS).document(subject)
    snapshot = ref.get()
    if not snapshot.exists:
        raise HTTPException(status_code=404, detail="利用者が見つかりません。")
    data = snapshot.to_dict() or {}
    next_status = "active" if data.get("memberships") else "pending"
    ref.set({
        "status": next_status,
        "unbanned_at": firestore.SERVER_TIMESTAMP,
        "unbanned_by": _audit_identity(admin),
        "updated_at": firestore.SERVER_TIMESTAMP,
    }, merge=True)
