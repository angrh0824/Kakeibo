import unittest
from unittest.mock import AsyncMock, patch

from fastapi import HTTPException
from fastapi.testclient import TestClient
from google.cloud import firestore
from google.cloud.firestore_v1 import _helpers as firestore_helpers

from app.auth import AuthenticatedUser, require_authorized_user, require_session_user
from app.config import settings
from app.main import app
from app.models import HouseholdInviteCreate
from app.services import tenant_service
from app.services.image_storage import upload_receipt_image
from app.services.tenant_service import (
    accept_invitation,
    approve_signup,
    authorize_identity,
    cancel_invitation,
    decline_invitation,
    invite_household_member,
    leave_household,
    list_incoming_invitations,
    remove_household_member,
    require_household_owner,
)


class _FakeBlob:
    def upload_from_string(self, content, content_type):
        self.content = content
        self.content_type = content_type


class _FakeBucket:
    def __init__(self):
        self.object_name = ""

    def blob(self, object_name):
        self.object_name = object_name
        return _FakeBlob()


class _FakeStorageClient:
    def __init__(self):
        self.value = _FakeBucket()

    def bucket(self, bucket_name):
        return self.value


class TenantAccessTests(unittest.TestCase):
    def test_local_identity_receives_legacy_household_context(self):
        identity = AuthenticatedUser(subject="local", email="local@example.com", name="Local")
        with patch.object(settings, "AUTH_REQUIRED", False):
            user = authorize_identity(identity)
        self.assertEqual(user.household_id, "family-main")
        self.assertEqual(user.household_role, "owner")
        self.assertTrue(user.is_admin)

    def test_platform_admin_cannot_invite_to_household_without_owner_role(self):
        admin = AuthenticatedUser(
            subject="admin", email="admin@example.com", is_admin=True,
            household_id="friend-home", household_role="member"
        )
        with self.assertRaises(HTTPException) as raised:
            require_household_owner(admin)
        self.assertEqual(raised.exception.status_code, 403)
        self.assertEqual(raised.exception.detail["code"], "owner_required")

    def test_invitation_email_is_normalized(self):
        invite = HouseholdInviteCreate(email="  Friend@Example.COM ")
        self.assertEqual(invite.email, "friend@example.com")

    @patch("app.services.image_storage._storage_client")
    def test_receipt_image_path_is_namespaced_by_household(self, storage_client):
        fake = _FakeStorageClient()
        storage_client.return_value = fake
        with patch.object(settings, "GCS_BUCKET_NAME", "private-bucket"):
            result = upload_receipt_image(b"jpeg-data", "personal-friend")
        self.assertTrue(result["object_name"].startswith("receipts/personal-friend/"))
        self.assertEqual(fake.value.object_name, result["object_name"])


def _deep_merge(existing, patch_data):
    merged = dict(existing or {})
    for key, value in patch_data.items():
        if value is firestore.DELETE_FIELD:
            merged.pop(key, None)
        elif isinstance(value, dict) and isinstance(merged.get(key), dict):
            merged[key] = _deep_merge(merged[key], value)
        elif isinstance(value, dict):
            merged[key] = _deep_merge({}, value)
        else:
            merged[key] = value
    return merged


def _nested_value(data, dotted):
    value = data
    for part in dotted.replace("`", "").split("."):
        if not isinstance(value, dict):
            return None
        value = value.get(part)
    return value


class _MemSnapshot:
    def __init__(self, ref, data):
        self.reference = ref
        self.id = ref.id
        self._data = data
        self.exists = data is not None

    def to_dict(self):
        return dict(self._data) if self._data is not None else None


class _MemDocRef:
    def __init__(self, store, path):
        self._store = store
        self.path = path
        self.id = path[-1]

    def get(self, transaction=None):
        return _MemSnapshot(self, self._store.docs.get(self.path))

    def set(self, data, merge=False):
        self._store.writes.append((self.path, data, merge))
        if merge and self.path in self._store.docs:
            self._store.docs[self.path] = _deep_merge(self._store.docs[self.path], data)
        else:
            self._store.docs[self.path] = _deep_merge({}, data)


class _MemQuery:
    def __init__(self, store, col_name, filters=(), limit_count=None):
        self._store = store
        self._col_name = col_name
        self._filters = list(filters)
        self._limit = limit_count

    def where(self, field, op, value):
        return _MemQuery(self._store, self._col_name, self._filters + [(field, op, value)], self._limit)

    def limit(self, count):
        return _MemQuery(self._store, self._col_name, self._filters, count)

    def stream(self):
        count = 0
        for path, data in list(self._store.docs.items()):
            if path[0] != self._col_name or len(path) != 2:
                continue
            matched = True
            for field, op, expected in self._filters:
                actual = _nested_value(data, field)
                if op == "==":
                    matched = matched and actual == expected
                elif op == ">":
                    matched = matched and isinstance(actual, str) and actual > expected
            if not matched:
                continue
            if self._limit is not None and count >= self._limit:
                return
            count += 1
            yield _MemSnapshot(_MemDocRef(self._store, path), data)


class _MemCollection(_MemQuery):
    def __init__(self, store, col_name):
        super().__init__(store, col_name)

    def document(self, doc_id):
        return _MemDocRef(self._store, (self._col_name, doc_id))


class _MemTransaction:
    def __init__(self, store):
        self._store = store
        self._ops = []
        self._id = None
        self._max_attempts = 1
        self._read_only = False

    def _begin(self, retry_id=None):
        self._id = b"tx"
        self._ops = []

    def _rollback(self):
        self._id = None
        self._ops = []

    def _commit(self):
        for ref, data, merge in self._ops:
            ref.set(data, merge=merge)
        self._id = None
        self._ops = []

    def _clean_up(self):
        self._id = None
        self._ops = []

    def set(self, ref, data, merge=False):
        self._ops.append((ref, data, merge))


class _MemTenantClient:
    def __init__(self, initial_docs=None):
        self.docs = dict(initial_docs or {})
        self.writes = []

    def collection(self, name):
        return _MemCollection(self, name)

    def transaction(self):
        return _MemTransaction(self)


OWNER = AuthenticatedUser(
    subject="owner-1", email="owner@example.com", name="Owner", status="active",
    household_id="family-main", household_name="わが家の家計簿", household_role="owner",
    households=[{"id": "family-main", "name": "わが家の家計簿", "role": "owner"}],
)

ADMIN = AuthenticatedUser(
    subject="admin-1", email="admin@example.com", name="Admin", status="active", is_admin=True,
    household_id="family-main", household_name="わが家の家計簿", household_role="owner",
    households=[{"id": "family-main", "name": "わが家の家計簿", "role": "owner"}],
)


class MembershipWriteTests(unittest.TestCase):
    def setUp(self):
        tenant_service.clear_household_cache()
        self.addCleanup(tenant_service.clear_household_cache)

    def _remove(self, stored):
        client = _MemTenantClient({("platform_users", "member-1"): stored})
        with patch("app.services.tenant_service._firestore_client", return_value=client):
            remove_household_member("member-1", OWNER)
        self.assertEqual(len(client.writes), 1)
        _, data, merge = client.writes[0]
        return data, merge

    def test_removed_member_loses_access_even_with_another_household(self):
        # 承認された人は必ず個人の家計簿も持つ。その状態でも解除した家計簿の権限が消えること。
        data, merge = self._remove({
            "memberships": {"family-main": "member", "personal-aaaa": "owner"},
            "default_household_id": "family-main",
        })
        self.assertTrue(merge)
        self.assertEqual(data["memberships"], {"family-main": firestore.DELETE_FIELD})
        self.assertEqual(data["default_household_id"], "personal-aaaa")

        # 実際にFirestoreへ送られる内容でも「その家計簿の項目を削除」になっていること。
        path = "projects/p/databases/(default)/documents/platform_users/member-1"
        write = firestore_helpers.pbs_for_set_with_merge(path, data, True)[0]._pb
        self.assertIn("memberships.`family-main`", list(write.update_mask.field_paths))
        self.assertNotIn("memberships", write.update.fields)

    def test_removing_the_last_household_clears_the_default(self):
        data, _ = self._remove({"memberships": {"family-main": "member"}, "default_household_id": "family-main"})
        self.assertEqual(data["memberships"], {"family-main": firestore.DELETE_FIELD})
        self.assertEqual(data["default_household_id"], "")

    def test_owner_cannot_be_removed(self):
        client = _MemTenantClient({("platform_users", "owner-2"): {"memberships": {"family-main": "owner"}}})
        with patch("app.services.tenant_service._firestore_client", return_value=client):
            with self.assertRaises(HTTPException) as raised:
                remove_household_member("owner-2", OWNER)
        self.assertEqual(raised.exception.status_code, 400)
        self.assertEqual(client.writes, [])

    def test_invitation_requires_consent_and_does_not_leak_account_status(self):
        client = _MemTenantClient({
            ("households", "family-main"): {"name": "わが家の家計簿", "owner_subject": "owner-1"},
            ("platform_users", "owner-1"): {"email": "owner@example.com", "status": "active", "memberships": {"family-main": "owner"}},
            ("platform_users", "friend-1"): {"email": "friend@example.com", "status": "active", "memberships": {"personal-bbbb": "owner"}},
            ("platform_users", "banned-1"): {"email": "banned@example.com", "status": "banned", "memberships": {}},
        })
        with patch("app.services.tenant_service._firestore_client", return_value=client):
            active_inv = invite_household_member("friend@example.com", OWNER)
            banned_inv = invite_household_member("banned@example.com", OWNER)
            unknown_inv = invite_household_member("unknown@example.com", OWNER)

        # 既存ユーザーもBAN中ユーザーも未登録ユーザーも、招待時点では同じ pending を返し、メンバーへ自動追加しない。
        self.assertEqual(active_inv["status"], "pending")
        self.assertEqual(banned_inv["status"], "pending")
        self.assertEqual(unknown_inv["status"], "pending")
        self.assertNotIn("family-main", client.docs[("platform_users", "friend-1")]["memberships"])

    def test_inviting_existing_member_of_same_household_is_rejected(self):
        client = _MemTenantClient({
            ("platform_users", "member-1"): {
                "email": "member@example.com", "status": "active", "memberships": {"family-main": "member"},
            },
        })
        with patch("app.services.tenant_service._firestore_client", return_value=client):
            with self.assertRaises(HTTPException) as raised:
                invite_household_member("member@example.com", OWNER)
        self.assertEqual(raised.exception.status_code, 400)

    def test_invitee_can_list_accept_and_decline_only_own_invitations(self):
        client = _MemTenantClient({
            ("households", "family-main"): {"name": "わが家の家計簿", "owner_subject": "owner-1"},
            ("households", "other-home"): {"name": "別の家計簿", "owner_subject": "owner-2"},
            ("platform_users", "friend-1"): {
                "email": "friend@example.com", "name": "Friend", "status": "active",
                "memberships": {"personal-bbbb": "owner"}, "default_household_id": "personal-bbbb",
            },
            ("platform_users", "other-user"): {
                "email": "other@example.com", "name": "Other", "status": "active",
                "memberships": {"personal-cccc": "owner"}, "default_household_id": "personal-cccc",
            },
        })
        friend = AuthenticatedUser(
            subject="friend-1", email="friend@example.com", name="Friend", status="active",
            household_id="personal-bbbb", household_name="Friendの家計簿", household_role="owner",
            households=[{"id": "personal-bbbb", "name": "Friendの家計簿", "role": "owner"}],
        )
        other_user = AuthenticatedUser(
            subject="other-user", email="other@example.com", name="Other", status="active",
            household_id="personal-cccc", household_name="Otherの家計簿", household_role="owner",
            households=[{"id": "personal-cccc", "name": "Otherの家計簿", "role": "owner"}],
        )
        other_owner = AuthenticatedUser(
            subject="owner-2", email="owner2@example.com", name="Owner2", status="active",
            household_id="other-home", household_name="別の家計簿", household_role="owner",
            households=[{"id": "other-home", "name": "別の家計簿", "role": "owner"}],
        )

        with patch("app.services.tenant_service._firestore_client", return_value=client), \
             patch.object(settings, "AUTH_REQUIRED", True):
            inv_accept = invite_household_member("friend@example.com", OWNER)
            inv_decline = invite_household_member("friend@example.com", other_owner)

            incoming = list_incoming_invitations(friend)
            self.assertEqual({item["id"] for item in incoming}, {inv_accept["id"], inv_decline["id"]})
            self.assertEqual(list_incoming_invitations(other_user), [])

            # 他人宛ての招待は承諾も辞退もできない。
            with self.assertRaises(HTTPException) as hijack:
                accept_invitation(inv_accept["id"], other_user)
            self.assertEqual(hijack.exception.status_code, 404)
            with self.assertRaises(HTTPException) as hijack_decline:
                decline_invitation(inv_decline["id"], other_user)
            self.assertEqual(hijack_decline.exception.status_code, 404)

            # 本人が承諾すると初めてメンバーに追加される。
            joined = accept_invitation(inv_accept["id"], friend)
            self.assertEqual(joined, {"id": "family-main", "name": "わが家の家計簿", "role": "member"})
            self.assertEqual(client.docs[("platform_users", "friend-1")]["memberships"]["family-main"], "member")
            self.assertEqual(client.docs[("household_invitations", inv_accept["id"])]["status"], "accepted")

            # 承諾済みの招待はオーナー側で取り消せない（accepted を上書きしない）。
            with self.assertRaises(HTTPException) as cancel_accepted:
                cancel_invitation(inv_accept["id"], OWNER)
            self.assertEqual(cancel_accepted.exception.status_code, 404)

            # 辞退した招待はメンバーに追加されず、未処理一覧からも消える。
            decline_invitation(inv_decline["id"], friend)
            self.assertNotIn("other-home", client.docs[("platform_users", "friend-1")]["memberships"])
            self.assertEqual(client.docs[("household_invitations", inv_decline["id"])]["status"], "declined")
            self.assertEqual(list_incoming_invitations(friend), [])

    def test_member_can_leave_shared_household_with_delete_field_mask(self):
        client = _MemTenantClient({
            ("platform_users", "friend-1"): {
                "email": "friend@example.com", "status": "active",
                "memberships": {"family-main": "member", "personal-bbbb": "owner"},
                "default_household_id": "family-main",
            },
        })
        member = AuthenticatedUser(
            subject="friend-1", email="friend@example.com", name="Friend", status="active",
            household_id="family-main", household_name="わが家の家計簿", household_role="member",
        )
        with patch("app.services.tenant_service._firestore_client", return_value=client):
            result = leave_household(member)

        self.assertEqual(result, {"left_household_id": "family-main", "fallback_household_id": "personal-bbbb"})
        self.assertEqual(client.docs[("platform_users", "friend-1")]["memberships"], {"personal-bbbb": "owner"})
        self.assertEqual(client.docs[("platform_users", "friend-1")]["default_household_id"], "personal-bbbb")

        _, data, merge = client.writes[-1]
        self.assertTrue(merge)
        path = "projects/p/databases/(default)/documents/platform_users/friend-1"
        write = firestore_helpers.pbs_for_set_with_merge(path, data, True)[0]._pb
        self.assertIn("memberships.`family-main`", list(write.update_mask.field_paths))
        self.assertNotIn("memberships", write.update.fields)

    def test_owner_and_single_household_member_cannot_leave(self):
        client = _MemTenantClient({
            ("platform_users", "owner-1"): {
                "email": "owner@example.com", "status": "active",
                "memberships": {"family-main": "owner", "other-home": "member"},
            },
            ("platform_users", "legacy-1"): {
                "email": "legacy@example.com", "status": "active",
                "memberships": {"family-main": "member"},
            },
        })
        legacy_only = AuthenticatedUser(
            subject="legacy-1", email="legacy@example.com", name="Legacy", status="active",
            household_id="family-main", household_name="わが家の家計簿", household_role="member",
        )
        with patch("app.services.tenant_service._firestore_client", return_value=client):
            with self.assertRaises(HTTPException) as owner_err:
                leave_household(OWNER)
            self.assertEqual(owner_err.exception.status_code, 400)
            with self.assertRaises(HTTPException) as last_err:
                leave_household(legacy_only)
            self.assertEqual(last_err.exception.status_code, 400)
        self.assertEqual(client.writes, [])

    def test_approve_signup_is_idempotent_and_keeps_invitations_pending(self):
        client = _MemTenantClient({
            ("platform_users", "new-1"): {
                "email": "new@example.com", "name": "New Friend", "status": "pending", "memberships": {},
            },
            ("signup_requests", "new-1"): {
                "email": "new@example.com", "name": "New Friend", "status": "pending",
            },
            ("household_invitations", "inv-1"): {
                "household_id": "family-main", "email": "new@example.com", "role": "member", "status": "pending",
            },
        })
        with patch("app.services.tenant_service._firestore_client", return_value=client):
            first = approve_signup("new-1", ADMIN)
            second = approve_signup("new-1", ADMIN)

        self.assertEqual(first["status"], "active")
        self.assertEqual(second["status"], "active")
        # 二重承認でも個人家計簿は1つだけ作られ、招待は本人承認待ち（pending）のまま残る。
        personal_households = [path[1] for path in client.docs if path[0] == "households"]
        self.assertEqual(len(personal_households), 1)
        self.assertEqual(client.docs[("platform_users", "new-1")]["memberships"], {personal_households[0]: "owner"})
        self.assertEqual(client.docs[("household_invitations", "inv-1")]["status"], "pending")

    def test_revoked_household_header_returns_409_without_silent_fallback(self):
        client = _MemTenantClient({
            ("households", "personal-bbbb"): {"name": "Friendの家計簿", "owner_subject": "friend-1"},
            ("platform_users", "friend-1"): {
                "email": "friend@example.com", "name": "Friend", "status": "active",
                "memberships": {"personal-bbbb": "owner"}, "default_household_id": "personal-bbbb",
            },
        })
        identity = AuthenticatedUser(subject="friend-1", email="friend@example.com", name="Friend")
        with patch("app.services.tenant_service._firestore_client", return_value=client), \
             patch.object(settings, "AUTH_REQUIRED", True):
            # 通常のAPI呼び出しでは黙って別家計簿へフォールバックせず 409 を返す。
            with self.assertRaises(HTTPException) as strict:
                authorize_identity(identity, "family-main", allow_household_fallback=False)
            self.assertEqual(strict.exception.status_code, 409)
            self.assertEqual(strict.exception.detail["code"], "household_access_revoked")

            # セッション確認（/api/auth/me）ではフォールバックして個人家計簿へ復旧できる。
            recovered = authorize_identity(identity, "family-main", allow_household_fallback=True)
            self.assertEqual(recovered.household_id, "personal-bbbb")

    @patch("app.api.endpoints.create_receipt")
    @patch("app.auth._verify_google_id_token")
    def test_api_blocks_write_to_revoked_household_and_recovers_via_auth_me(self, verify_token, create_receipt):
        verify_token.return_value = {
            "sub": "friend-1", "email": "friend@example.com", "email_verified": True, "name": "Friend",
        }
        client = _MemTenantClient({
            ("households", "personal-bbbb"): {"name": "Friendの家計簿", "owner_subject": "friend-1"},
            ("platform_users", "friend-1"): {
                "email": "friend@example.com", "name": "Friend", "status": "active",
                "memberships": {"personal-bbbb": "owner"}, "default_household_id": "personal-bbbb",
            },
        })
        api = TestClient(app)
        headers = {"Authorization": "Bearer valid-token", "X-Household-ID": "family-main"}
        receipt_body = {
            "date": "2026-12-30", "store": "家族スーパー",
            "items": [{"name": "牛乳", "price": 200, "quantity": 1, "category": "食費"}],
        }
        with patch("app.services.tenant_service._firestore_client", return_value=client), \
             patch.object(settings, "AUTH_REQUIRED", True), \
             patch.object(settings, "GOOGLE_OAUTH_CLIENT_ID", "test-client-id"):
            write_resp = api.post("/api/receipts", json=receipt_body, headers=headers)
            me_resp = api.get("/api/auth/me", headers=headers)

        self.assertEqual(write_resp.status_code, 409)
        self.assertEqual(write_resp.json()["detail"]["code"], "household_access_revoked")
        create_receipt.assert_not_called()
        self.assertEqual(me_resp.status_code, 200)
        self.assertEqual(me_resp.json()["household"]["id"], "personal-bbbb")

    @patch("app.api.endpoints._record_activity_safely", new_callable=AsyncMock)
    def test_incoming_invitation_and_leave_endpoints(self, record):
        client = _MemTenantClient({
            ("households", "family-main"): {"name": "わが家の家計簿", "owner_subject": "owner-1"},
            ("households", "personal-bbbb"): {"name": "Friendの家計簿", "owner_subject": "friend-1"},
            ("platform_users", "friend-1"): {
                "email": "friend@example.com", "name": "Friend", "status": "active",
                "memberships": {"personal-bbbb": "owner"}, "default_household_id": "personal-bbbb",
            },
            ("household_invitations", "inv-family"): {
                "household_id": "family-main", "household_name": "わが家の家計簿",
                "email": "friend@example.com", "role": "member", "status": "pending",
                "invited_by": {"name": "Owner", "email": "owner@example.com"},
            },
        })
        friend_personal = AuthenticatedUser(
            subject="friend-1", email="friend@example.com", name="Friend", status="active",
            household_id="personal-bbbb", household_name="Friendの家計簿", household_role="owner",
            households=[{"id": "personal-bbbb", "name": "Friendの家計簿", "role": "owner"}],
        )
        friend_family = AuthenticatedUser(
            subject="friend-1", email="friend@example.com", name="Friend", status="active",
            household_id="family-main", household_name="わが家の家計簿", household_role="member",
            households=[
                {"id": "personal-bbbb", "name": "Friendの家計簿", "role": "owner"},
                {"id": "family-main", "name": "わが家の家計簿", "role": "member"},
            ],
        )
        api = TestClient(app)
        self.addCleanup(app.dependency_overrides.clear)
        app.dependency_overrides[require_session_user] = lambda: friend_personal
        app.dependency_overrides[require_authorized_user] = lambda: friend_family

        with patch("app.services.tenant_service._firestore_client", return_value=client), \
             patch.object(settings, "AUTH_REQUIRED", True):
            inc = api.get("/api/household/invitations/incoming")
            self.assertEqual(inc.status_code, 200)
            self.assertEqual(inc.json()["count"], 1)

            acc = api.post("/api/household/invitations/inv-family/accept")
            self.assertEqual(acc.status_code, 200)
            self.assertEqual(acc.json()["household"]["id"], "family-main")

            left = api.post("/api/household/leave")
            self.assertEqual(left.status_code, 200)
            self.assertEqual(left.json()["left_household_id"], "family-main")
            self.assertEqual(left.json()["fallback_household_id"], "personal-bbbb")


if __name__ == "__main__":
    unittest.main()
