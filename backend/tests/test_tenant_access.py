import unittest
from unittest.mock import patch

from fastapi import HTTPException

from app.auth import AuthenticatedUser
from app.config import settings
from app.models import HouseholdInviteCreate
from app.services.image_storage import upload_receipt_image
from google.cloud import firestore
from google.cloud.firestore_v1 import _helpers as firestore_helpers

from app.services.tenant_service import (
    authorize_identity,
    invite_household_member,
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


class _FakeSnapshot:
    def __init__(self, data, reference=None):
        self._data = data
        self.exists = data is not None
        self.reference = reference

    def to_dict(self):
        return self._data


class _FakeUserRef:
    """Records what would be written to a platform_users document."""

    def __init__(self, data):
        self._data = data
        self.writes = []

    def get(self):
        return _FakeSnapshot(self._data, self)

    def set(self, data, merge=False):
        self.writes.append((data, merge))


class _FakeQuery:
    def __init__(self, snapshots):
        self._snapshots = snapshots

    def where(self, *args, **kwargs):
        return self

    def limit(self, count):
        return self

    def stream(self):
        return iter(self._snapshots)


class _FakeCollection:
    def __init__(self, ref, snapshots=()):
        self._ref = ref
        self._snapshots = list(snapshots)

    def document(self, document_id):
        return self._ref

    def where(self, *args, **kwargs):
        return _FakeQuery(self._snapshots)


class _FakeTenantClient:
    def __init__(self, collections):
        self._collections = collections

    def collection(self, name):
        return self._collections[name]


OWNER = AuthenticatedUser(
    subject="owner-1", email="owner@example.com", name="Owner", status="active",
    household_id="family-main", household_name="わが家の家計簿", household_role="owner",
)


class MembershipWriteTests(unittest.TestCase):
    def _remove(self, stored):
        ref = _FakeUserRef(stored)
        client = _FakeTenantClient({"platform_users": _FakeCollection(ref)})
        with patch("app.services.tenant_service._firestore_client", return_value=client):
            remove_household_member("member-1", OWNER)
        self.assertEqual(len(ref.writes), 1)
        return ref.writes[0]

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
        ref = _FakeUserRef({"memberships": {"family-main": "owner"}})
        client = _FakeTenantClient({"platform_users": _FakeCollection(ref)})
        with patch("app.services.tenant_service._firestore_client", return_value=client):
            with self.assertRaises(HTTPException) as raised:
                remove_household_member("owner-2", OWNER)
        self.assertEqual(raised.exception.status_code, 400)
        self.assertEqual(ref.writes, [])

    def test_invitation_adds_only_the_invited_household(self):
        target = _FakeUserRef({"status": "active", "memberships": {"personal-bbbb": "owner"}})
        invitations = _FakeUserRef(None)
        client = _FakeTenantClient({
            "platform_users": _FakeCollection(target, [_FakeSnapshot(target._data, target)]),
            "household_invitations": _FakeCollection(invitations),
        })
        with patch("app.services.tenant_service._firestore_client", return_value=client):
            invitation = invite_household_member("friend@example.com", OWNER)
        self.assertEqual(invitation["status"], "accepted")
        data, merge = target.writes[0]
        self.assertTrue(merge)
        self.assertEqual(data["memberships"], {"family-main": "member"})


if __name__ == "__main__":
    unittest.main()
