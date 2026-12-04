"""Firestore-backed receipt persistence isolated by household."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import logging
import threading
import uuid
from typing import Any, Dict, List, Optional

from google.api_core.exceptions import NotFound
from google.cloud import firestore

from app.auth import AuthenticatedUser
from app.config import settings
from app.models import ItemMasterUpdate, ReceiptWrite
from app.services.image_storage import ImageStorageError, delete_receipt_image, validate_household_image
from app.services.tenant_service import legacy_household_id

logger = logging.getLogger(__name__)
HOUSEHOLDS = "households"
COLLECTION_NAME = "receipts"
LEGACY_COLLECTION_NAME = "receipts"
MIGRATION_DOCUMENT = "legacy-receipts-to-households-v1"
# 削除した記録の「消した印」。前回の同期以降に消えた記録を、端末へ伝えるために残す。
TOMBSTONE_COLLECTION_NAME = "receipt_tombstones"
# 次回の同期の起点は、実際の時刻より少し前にする。書き込みの時刻が付いてから読めるようになるまでの
# わずかな時間差や時計のずれで、変更を取りこぼさないため（重なった分は同じ内容を上書きするだけ）。
SYNC_SAFETY_MARGIN = timedelta(minutes=5)
# 「消した印」を残す期間と、差分での同期を認める起点の古さ。起点がこれより古い端末は全件を読み直す。
TOMBSTONE_RETENTION = timedelta(days=400)
SYNC_MAX_CURSOR_AGE = timedelta(days=365)
_client: Optional[firestore.Client] = None
_client_lock = threading.Lock()
_migration_lock = threading.Lock()
_migration_checked = False


class SharedStorageError(RuntimeError):
    """Raised when Firestore cannot complete a household-data operation."""


class ReceiptNotFoundError(SharedStorageError):
    """Raised when a receipt document does not exist in the selected household."""


class InvalidReceiptError(SharedStorageError):
    """Raised when a receipt refers to data the household cannot use."""


def _firestore_client() -> firestore.Client:
    global _client
    if _client is None:
        with _client_lock:
            if _client is None:
                try:
                    _client = firestore.Client(database=settings.FIRESTORE_DATABASE)
                except Exception as exc:
                    raise SharedStorageError("共有データベースへ接続できませんでした。") from exc
    return _client


def _receipts_collection(household_id: str) -> Any:
    if not household_id:
        raise SharedStorageError("家計簿が選択されていません。")
    return _firestore_client().collection(HOUSEHOLDS).document(household_id).collection(COLLECTION_NAME)


def _tombstones_collection(household_id: str) -> Any:
    if not household_id:
        raise SharedStorageError("家計簿が選択されていません。")
    return (
        _firestore_client()
        .collection(HOUSEHOLDS)
        .document(household_id)
        .collection(TOMBSTONE_COLLECTION_NAME)
    )


def new_sync_cursor(now: Optional[datetime] = None) -> str:
    """The starting point a device should send on its next sync.

    Take it BEFORE reading, so anything written while the read is running is
    picked up by the next sync.
    """
    moment = now or datetime.now(timezone.utc)
    return (moment - SYNC_SAFETY_MARGIN).isoformat()


def parse_sync_cursor(value: str, now: Optional[datetime] = None) -> Optional[datetime]:
    """Return the starting point for a changes-only sync, or None when a full read is needed."""
    text = str(value or "").strip()
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return None
    moment = now or datetime.now(timezone.utc)
    if parsed > moment:
        # 未来の時刻を起点にすると、それまでの変更をすべて取りこぼす。全件を読み直させる。
        return None
    if moment - parsed > SYNC_MAX_CURSOR_AGE:
        return None
    return parsed


def _audit_user(user: AuthenticatedUser) -> Dict[str, str]:
    return {"subject": user.subject, "email": user.email, "name": user.name or user.email}


def _json_value(value: Any) -> Any:
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, dict):
        return {key: _json_value(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_json_value(item) for item in value]
    return value


def _receipt_from_snapshot(snapshot: Any) -> Dict[str, Any]:
    data = snapshot.to_dict() or {}
    data["id"] = snapshot.id
    return _json_value(data)


def ensure_legacy_family_migrated(household_id: str) -> None:
    """Copy the existing root receipts into the original family household once.

    Root documents are intentionally retained as a rollback copy. All new reads and
    writes use the household subcollection after this idempotent migration.
    """
    global _migration_checked
    if household_id != legacy_household_id() or _migration_checked:
        return
    with _migration_lock:
        if _migration_checked:
            return
        try:
            client = _firestore_client()
            marker = client.collection("system").document(MIGRATION_DOCUMENT)
            if (marker.get().to_dict() or {}).get("completed"):
                _migration_checked = True
                return
            target = _receipts_collection(household_id)
            copied = 0
            for snapshot in client.collection(LEGACY_COLLECTION_NAME).stream():
                destination = target.document(snapshot.id)
                if destination.get().exists:
                    continue
                data = snapshot.to_dict() or {}
                data["household_id"] = household_id
                data["migrated_from_legacy"] = True
                destination.set(data)
                copied += 1
            marker.set({
                "completed": True,
                "household_id": household_id,
                "copied_receipts": copied,
                "completed_at": firestore.SERVER_TIMESTAMP,
            })
            _migration_checked = True
        except Exception as exc:
            logger.error("Legacy family receipt migration failed", exc_info=True)
            raise SharedStorageError("既存の家族レシートを新しい家計簿へ移行できませんでした。") from exc


def list_receipts(household_id: str) -> List[Dict[str, Any]]:
    try:
        ensure_legacy_family_migrated(household_id)
        receipts = [_receipt_from_snapshot(snapshot) for snapshot in _receipts_collection(household_id).stream()]
        return sorted(receipts, key=lambda receipt: str(receipt.get("date") or ""), reverse=True)
    except SharedStorageError:
        raise
    except Exception as exc:
        logger.error("Firestore receipt listing failed", exc_info=True)
        raise SharedStorageError("選択中の家計簿を読み込めませんでした。") from exc


def list_receipt_changes(household_id: str, since: datetime) -> Dict[str, Any]:
    """Receipts written after ``since`` and the ids of receipts deleted after it.

    The cost follows the number of changes, not the size of the household's history:
    a household where nothing changed costs two small queries however many receipts it has.
    """
    try:
        ensure_legacy_family_migrated(household_id)
        changed_query = _receipts_collection(household_id).where("updated_at", ">", since)
        receipts = [_receipt_from_snapshot(snapshot) for snapshot in changed_query.stream()]
        deleted_query = _tombstones_collection(household_id).where("deleted_at", ">", since)
        # いま実在する記録は「消えた」と伝えない（全件を読んだ端末と、変わった分だけ読んだ端末とで結果を食い違わせない）。
        changed_ids = {receipt.get("id") for receipt in receipts}
        deleted_ids = [snapshot.id for snapshot in deleted_query.stream() if snapshot.id not in changed_ids]
        receipts.sort(key=lambda receipt: str(receipt.get("date") or ""), reverse=True)
        return {"receipts": receipts, "deleted_ids": deleted_ids}
    except SharedStorageError:
        raise
    except Exception as exc:
        logger.error("Firestore receipt change listing failed", exc_info=True)
        raise SharedStorageError("選択中の家計簿の変更を読み込めませんでした。") from exc


def get_receipt(household_id: str, receipt_id: str) -> Dict[str, Any]:
    try:
        ensure_legacy_family_migrated(household_id)
        snapshot = _receipts_collection(household_id).document(receipt_id).get()
        if not snapshot.exists:
            raise ReceiptNotFoundError("レシートが見つかりません。")
        return _receipt_from_snapshot(snapshot)
    except SharedStorageError:
        raise
    except Exception as exc:
        logger.error("Firestore receipt read failed", exc_info=True)
        raise SharedStorageError("選択中のレシートを読み込めませんでした。") from exc


def create_receipt(household_id: str, payload: ReceiptWrite, user: AuthenticatedUser) -> Dict[str, Any]:
    try:
        ensure_legacy_family_migrated(household_id)
        document = _receipts_collection(household_id).document(uuid.uuid4().hex)
        data = payload.model_dump(mode="json")
        _check_image_reference(household_id, data.get("image_storage"))
        data.update({
            "household_id": household_id,
            "created_at": firestore.SERVER_TIMESTAMP,
            "updated_at": firestore.SERVER_TIMESTAMP,
            "created_by": _audit_user(user),
            "updated_by": _audit_user(user),
        })
        document.set(data)
        return _receipt_from_snapshot(document.get())
    except SharedStorageError:
        raise
    except Exception as exc:
        logger.error("Firestore receipt creation failed", exc_info=True)
        raise SharedStorageError("レシートを登録できませんでした。") from exc


def update_receipt(household_id: str, receipt_id: str, payload: ReceiptWrite, user: AuthenticatedUser) -> Dict[str, Any]:
    try:
        ensure_legacy_family_migrated(household_id)
        document = _receipts_collection(household_id).document(receipt_id)
        existing = document.get()
        if not existing.exists:
            raise ReceiptNotFoundError("レシートが見つかりません。")
        previous = existing.to_dict() or {}
        data = payload.model_dump(mode="json")
        previous_image = previous.get("image_storage") or {}
        if data.get("image_storage") is None and previous_image:
            data["image_storage"] = previous_image
        elif (data.get("image_storage") or {}).get("object_name") != previous_image.get("object_name"):
            _check_image_reference(household_id, data.get("image_storage"))
        data.update({
            "household_id": household_id,
            "updated_at": firestore.SERVER_TIMESTAMP,
            "updated_by": _audit_user(user),
        })
        try:
            # update は「その記録がいまも存在すること」を条件に書き込む。読んでから書くまでの間に
            # ほかの端末が削除していた場合に、消えた記録を作り直してしまわないようにする。
            document.update(data)
        except NotFound as exc:
            raise ReceiptNotFoundError("レシートが見つかりません。") from exc
        saved = document.get()
        if not saved.exists:
            # 書き込んだ直後に、ほかの端末が削除した。中身のない記録を返さず、「見つからない」と答える。
            raise ReceiptNotFoundError("レシートが見つかりません。")
        return _receipt_from_snapshot(saved)
    except SharedStorageError:
        raise
    except Exception as exc:
        logger.error("Firestore receipt update failed", exc_info=True)
        raise SharedStorageError("レシートを更新できませんでした。") from exc


def _check_image_reference(household_id: str, image_storage: Optional[Dict[str, Any]]) -> None:
    """Reject receipts that point at another household's stored image."""
    object_name = str((image_storage or {}).get("object_name") or "")
    if not object_name:
        return
    try:
        validate_household_image(object_name, household_id)
    except ImageStorageError as exc:
        raise InvalidReceiptError("この家計簿で読み取った画像ではありません。") from exc


def _image_is_referenced(household_id: str, object_name: str) -> bool:
    # 1枚の写真に複数のレシートがある場合、ほかの記録がまだ同じ画像を使っている。
    query = _receipts_collection(household_id).where("image_storage.object_name", "==", object_name).limit(1)
    return any(True for _ in query.stream())


def delete_receipt(household_id: str, receipt_id: str) -> Dict[str, Any]:
    try:
        ensure_legacy_family_migrated(household_id)
        document = _receipts_collection(household_id).document(receipt_id)
        snapshot = document.get()
        if not snapshot.exists:
            raise ReceiptNotFoundError("レシートが見つかりません。")
        receipt = _receipt_from_snapshot(snapshot)
        # 記録の削除と「消した印」は必ず同時に書く。片方だけ成功すると、
        # ほかの端末にいつまでも消えた記録が残ってしまう。
        batch = _firestore_client().batch()
        batch.delete(document)
        batch.set(_tombstones_collection(household_id).document(receipt_id), {
            "deleted_at": firestore.SERVER_TIMESTAMP,
            "expire_at": datetime.now(timezone.utc) + TOMBSTONE_RETENTION,
        })
        batch.commit()

        image_deleted = False
        image_storage = receipt.get("image_storage") or {}
        object_name = str(image_storage.get("object_name") or "")
        if object_name and not _image_is_referenced(household_id, object_name):
            try:
                image_deleted = delete_receipt_image(validate_household_image(object_name, household_id))
            except ImageStorageError:
                logger.warning("Receipt deleted but its orphan image could not be removed", exc_info=True)
        return {"receipt": receipt, "image_deleted": image_deleted}
    except SharedStorageError:
        raise
    except Exception as exc:
        logger.error("Firestore receipt deletion failed", exc_info=True)
        raise SharedStorageError("レシートを削除できませんでした。") from exc


def update_item_master(household_id: str, payload: ItemMasterUpdate, user: AuthenticatedUser) -> Dict[str, int]:
    """Rename an item (and set its category) across all receipts.

    Returns how many receipts were changed and how many were read to find them.
    """
    try:
        ensure_legacy_family_migrated(household_id)
        client = _firestore_client()
        batch = client.batch()
        pending_writes = 0
        affected_receipts = 0
        scanned_receipts = 0
        for snapshot in _receipts_collection(household_id).stream():
            scanned_receipts += 1
            data = snapshot.to_dict() or {}
            items = list(data.get("items") or [])
            changed = False
            for item in items:
                if str(item.get("name") or "") == payload.old_name:
                    item["name"] = payload.new_name
                    item["category"] = payload.category
                    changed = True
            if not changed:
                continue
            batch.update(snapshot.reference, {
                "items": items,
                "updated_at": firestore.SERVER_TIMESTAMP,
                "updated_by": _audit_user(user),
            })
            pending_writes += 1
            affected_receipts += 1
            if pending_writes >= 400:
                batch.commit()
                batch = client.batch()
                pending_writes = 0
        if pending_writes:
            batch.commit()
        return {"affected_receipts": affected_receipts, "scanned_receipts": scanned_receipts}
    except SharedStorageError:
        raise
    except Exception as exc:
        logger.error("Firestore item master update failed", exc_info=True)
        raise SharedStorageError("商品マスタを更新できませんでした。") from exc
