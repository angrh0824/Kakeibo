"""利用者が増えても、1回あたりの処理量が増えないことを確かめるテスト。

- 同期は「前回から変わった分」だけを返す（記録の総数に比例しない）。
- メンバー一覧は、その家計簿のメンバーだけを読む（全利用者を読まない）。
- 利用量の記録は、リクエストごとではなくまとめて書く。
- Googleの証明書は毎回取りに行かない。
"""

from datetime import datetime, timedelta, timezone
from io import BytesIO
import gzip
import json
import unittest
from unittest.mock import AsyncMock, patch

from fastapi.testclient import TestClient
from google.api_core.exceptions import NotFound
from google.auth import exceptions as google_exceptions
from google.cloud import firestore
from PIL import Image

from app import auth as auth_module
from app.auth import AuthenticatedUser, CachingCertsTransport, require_authorized_user
from app.config import settings
from app.main import app
from app.models import ItemMasterUpdate, ReceiptWrite
from app.services import billing_service, image_storage, shared_storage, tenant_service
from app.services.shared_storage import (
    SYNC_MAX_CURSOR_AGE,
    SYNC_SAFETY_MARGIN,
    ReceiptNotFoundError,
    delete_receipt,
    list_receipt_changes,
    update_item_master,
    update_receipt,
    new_sync_cursor,
    parse_sync_cursor,
)

NOW = datetime(2026, 12, 3, 12, 0, 0, tzinfo=timezone.utc)


# ===== Firestore の代わりに使う、メモリ上の小さな入れ物 =====
class FakeStore:
    def __init__(self):
        self.documents = {}
        self.now = NOW
        self.commits = 0
        self.single_writes = 0
        self.document_reads = 0
        # 問い合わせ（一覧の読み取り）で返した文書の数。
        self.stream_reads = 0
        self.queries = []

    def resolve(self, data):
        resolved = {}
        for key, value in data.items():
            if value is firestore.SERVER_TIMESTAMP:
                resolved[key] = self.now
            elif isinstance(value, dict):
                resolved[key] = self.resolve(value)
            else:
                resolved[key] = value
        return resolved


class FakeSnapshot:
    def __init__(self, reference, data):
        self.reference = reference
        self.id = reference.id
        self._data = data
        self.exists = data is not None

    def to_dict(self):
        return dict(self._data) if self._data is not None else None


def _deep_merge_set(existing, resolved):
    merged = dict(existing)
    for key, value in resolved.items():
        if value is firestore.DELETE_FIELD:
            merged.pop(key, None)
        elif isinstance(value, dict) and isinstance(merged.get(key), dict):
            merged[key] = _deep_merge_set(merged[key], value)
        elif isinstance(value, dict):
            merged[key] = _deep_merge_set({}, value)
        else:
            merged[key] = value
    return merged


class FakeDocument:
    def __init__(self, store, path):
        self._store = store
        self.path = path
        self.id = path[-1]

    def collection(self, name):
        return FakeCollection(self._store, self.path + (name,))

    def get(self, transaction=None):
        self._store.document_reads += 1
        return FakeSnapshot(self, self._store.documents.get(self.path))

    def _apply_set(self, data, merge=False):
        resolved = self._store.resolve(data)
        if merge and self.path in self._store.documents:
            self._store.documents[self.path] = _deep_merge_set(self._store.documents[self.path], resolved)
        else:
            self._store.documents[self.path] = _deep_merge_set({}, resolved)

    def _apply_delete(self):
        self._store.documents.pop(self.path, None)

    def set(self, data, merge=False):
        self._store.single_writes += 1
        self._apply_set(data, merge)

    def _apply_update(self, data):
        # 本物と同じく、存在しない文書の update は失敗する（作り直さない）。
        if self.path not in self._store.documents:
            raise NotFound("no document to update")
        self._apply_set(data, merge=True)

    def update(self, data):
        self._store.single_writes += 1
        self._apply_update(data)

    def delete(self):
        self._store.single_writes += 1
        self._apply_delete()


def _field(data, dotted):
    value = data
    for part in dotted.replace("`", "").split("."):
        if not isinstance(value, dict):
            return None
        value = value.get(part)
    return value


class FakeQuery:
    def __init__(self, store, path, filters, limit=None):
        self._store = store
        self._path = path
        self._filters = filters
        self._limit = limit

    def where(self, field, op, value):
        return FakeQuery(self._store, self._path, self._filters + [(field, op, value)], self._limit)

    def limit(self, count):
        return FakeQuery(self._store, self._path, self._filters, count)

    def stream(self):
        self._store.queries.append((self._path, list(self._filters)))
        found = 0
        for path, data in list(self._store.documents.items()):
            if path[:-1] != self._path:
                continue
            matched = True
            for field, op, expected in self._filters:
                actual = _field(data, field)
                if op == "==":
                    matched = matched and actual == expected
                elif op == ">":
                    matched = matched and actual is not None and type(actual) is type(expected) and actual > expected
                else:
                    raise AssertionError(f"unsupported operator {op}")
            if matched:
                if self._limit is not None and found >= self._limit:
                    return
                found += 1
                self._store.stream_reads += 1
                yield FakeSnapshot(FakeDocument(self._store, path), data)


class FakeCollection(FakeQuery):
    def __init__(self, store, path):
        super().__init__(store, path, [], None)

    def document(self, document_id):
        return FakeDocument(self._store, self._path + (document_id,))


class FakeBatch:
    def __init__(self, store):
        self._store = store
        self._operations = []

    def set(self, reference, data, merge=False):
        self._operations.append(("set", reference, data, merge))

    def update(self, reference, data):
        self._operations.append(("update", reference, data, True))

    def delete(self, reference):
        self._operations.append(("delete", reference, None, False))

    def commit(self):
        self._store.commits += 1
        for kind, reference, data, merge in self._operations:
            if kind == "set":
                reference._apply_set(data, merge)
            elif kind == "update":
                reference._apply_update(data)
            else:
                reference._apply_delete()
        self._operations = []


class FakeTransaction:
    def __init__(self, store):
        self._store = store
        self._operations = []
        self._id = None
        self._max_attempts = 1
        self._read_only = False

    def _begin(self, retry_id=None):
        self._id = b"fake-tx"
        self._operations = []

    def _rollback(self):
        self._id = None
        self._operations = []

    def _commit(self):
        self._store.commits += 1
        for kind, reference, data, merge in self._operations:
            if kind == "set":
                reference._apply_set(data, merge)
            elif kind == "update":
                reference._apply_update(data)
            else:
                reference._apply_delete()
        self._id = None
        self._operations = []

    def _clean_up(self):
        self._id = None
        self._operations = []

    def set(self, reference, data, merge=False):
        self._operations.append(("set", reference, data, merge))

    def update(self, reference, data):
        self._operations.append(("update", reference, data, True))

    def delete(self, reference):
        self._operations.append(("delete", reference, None, False))


class FakeClient:
    def __init__(self, store=None):
        self.store = store or FakeStore()

    def collection(self, name):
        return FakeCollection(self.store, (name,))

    def batch(self):
        return FakeBatch(self.store)

    def transaction(self):
        return FakeTransaction(self.store)


def _receipt_path(receipt_id, household="home-test"):
    return ("households", household, "receipts", receipt_id)


def _tombstone_path(receipt_id, household="home-test"):
    return ("households", household, "receipt_tombstones", receipt_id)


# ===== 差分同期 =====
class SyncCursorTests(unittest.TestCase):
    def test_new_cursor_is_earlier_than_now_by_the_safety_margin(self):
        self.assertEqual(datetime.fromisoformat(new_sync_cursor(NOW)), NOW - SYNC_SAFETY_MARGIN)

    def test_cursor_round_trips(self):
        self.assertEqual(parse_sync_cursor(new_sync_cursor(NOW), NOW), NOW - SYNC_SAFETY_MARGIN)

    def test_missing_or_broken_cursor_means_full_read(self):
        for value in ["", "   ", "yesterday", "2026-12-03T12:00:00", "1764763200"]:
            self.assertIsNone(parse_sync_cursor(value, NOW), value)

    def test_future_cursor_means_full_read(self):
        # 未来を起点にすると、それまでの変更を黙って取りこぼす。
        self.assertIsNone(parse_sync_cursor((NOW + timedelta(seconds=1)).isoformat(), NOW))

    def test_very_old_cursor_means_full_read(self):
        old = NOW - SYNC_MAX_CURSOR_AGE - timedelta(days=1)
        self.assertIsNone(parse_sync_cursor(old.isoformat(), NOW))
        recent = NOW - SYNC_MAX_CURSOR_AGE + timedelta(days=1)
        self.assertEqual(parse_sync_cursor(recent.isoformat(), NOW), recent)

    def test_z_suffix_is_accepted(self):
        self.assertEqual(parse_sync_cursor("2026-12-03T11:00:00Z", NOW), NOW - timedelta(hours=1))


class ReceiptChangeTests(unittest.TestCase):
    def setUp(self):
        self.client = FakeClient()
        self.store = self.client.store
        patcher = patch("app.services.shared_storage._firestore_client", return_value=self.client)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _put(self, receipt_id, updated_at, **extra):
        self.store.documents[_receipt_path(receipt_id)] = {"date": "2026-12-01", "updated_at": updated_at, **extra}

    def test_only_receipts_changed_after_the_cursor_are_read(self):
        for index in range(500):
            self._put(f"old-{index}", NOW - timedelta(days=30))
        self._put("new-1", NOW - timedelta(minutes=1), date="2026-12-02")
        self._put("new-2", NOW - timedelta(minutes=2), date="2026-12-03")

        changes = list_receipt_changes("home-test", NOW - timedelta(hours=1))

        self.assertEqual([receipt["id"] for receipt in changes["receipts"]], ["new-2", "new-1"])
        self.assertEqual(changes["deleted_ids"], [])
        # 記録が500件あっても、問い合わせは「記録の変更」と「消した印」の2回だけ。
        self.assertEqual(len(self.store.queries), 2)
        self.assertEqual(self.store.queries[0][1][0][:2], ("updated_at", ">"))
        self.assertEqual(self.store.queries[1][1][0][:2], ("deleted_at", ">"))

    def test_other_households_are_never_included(self):
        self._put("mine", NOW - timedelta(minutes=1))
        self.store.documents[_receipt_path("theirs", "home-other")] = {"updated_at": NOW - timedelta(minutes=1)}
        self.store.documents[_tombstone_path("their-deleted", "home-other")] = {"deleted_at": NOW - timedelta(minutes=1)}

        changes = list_receipt_changes("home-test", NOW - timedelta(hours=1))

        self.assertEqual([receipt["id"] for receipt in changes["receipts"]], ["mine"])
        self.assertEqual(changes["deleted_ids"], [])

    def test_delete_leaves_a_tombstone_in_the_same_commit(self):
        self._put("gone", NOW - timedelta(days=3))
        with patch.object(self.store, "now", NOW):
            result = delete_receipt("home-test", "gone")

        self.assertEqual(result["receipt"]["id"], "gone")
        self.assertNotIn(_receipt_path("gone"), self.store.documents)
        tombstone = self.store.documents[_tombstone_path("gone")]
        self.assertEqual(tombstone["deleted_at"], NOW)
        self.assertGreater(tombstone["expire_at"], datetime.now(timezone.utc) + timedelta(days=365))
        # 削除と印は1回のまとめ書きで行う（片方だけ成功する状態を作らない）。
        self.assertEqual(self.store.commits, 1)
        self.assertEqual(self.store.single_writes, 0)

    def test_deleted_receipt_is_reported_to_other_devices(self):
        self._put("gone", NOW - timedelta(days=3))
        delete_receipt("home-test", "gone")

        changes = list_receipt_changes("home-test", NOW - timedelta(hours=1))

        self.assertEqual(changes["receipts"], [])
        self.assertEqual(changes["deleted_ids"], ["gone"])

    def test_old_tombstones_are_not_sent_again(self):
        self.store.documents[_tombstone_path("long-gone")] = {"deleted_at": NOW - timedelta(days=10)}
        changes = list_receipt_changes("home-test", NOW - timedelta(hours=1))
        self.assertEqual(changes["deleted_ids"], [])

    def test_receipt_that_exists_is_never_reported_as_deleted(self):
        # 「消した印」が残っていても、記録が実在するなら「消えた」とは伝えない
        # （全件を読んだ端末と、変わった分だけ読んだ端末とで、結果を食い違わせない）。
        self._put("back", NOW - timedelta(minutes=1))
        self.store.documents[_tombstone_path("back")] = {"deleted_at": NOW - timedelta(minutes=2)}
        self.store.documents[_tombstone_path("gone")] = {"deleted_at": NOW - timedelta(minutes=2)}

        changes = list_receipt_changes("home-test", NOW - timedelta(hours=1))

        self.assertEqual([receipt["id"] for receipt in changes["receipts"]], ["back"])
        self.assertEqual(changes["deleted_ids"], ["gone"])

    @staticmethod
    def _edit(store="新しい店"):
        return ReceiptWrite(
            date="2026-12-02T10:00",
            store=store,
            items=[{"name": "卵", "price": 200, "quantity": 1, "category": "食費"}],
        )

    @staticmethod
    def _editor():
        return AuthenticatedUser(subject="user-1", email="user1@example.com", name="User One", household_id="home-test")

    def test_edit_keeps_what_the_form_does_not_send(self):
        created = NOW - timedelta(days=9)
        self._put("r1", NOW - timedelta(days=1), store="古い店", total=100, created_at=created,
                  image_storage={"object_name": "receipts/home-test/2026/12/a.jpg", "bucket": "b"})

        saved = update_receipt("home-test", "r1", self._edit(), self._editor())

        stored = self.store.documents[_receipt_path("r1")]
        self.assertEqual(saved["store"], "新しい店")
        self.assertEqual((stored["store"], stored["total"]), ("新しい店", 200))
        # 変更した時刻が付く（ほかの端末が「変わった分」として受け取れる）。
        self.assertEqual(stored["updated_at"], NOW)
        # 画面から送られない項目（作成日時、保存済みの写真）は残る。
        self.assertEqual(stored["created_at"], created)
        self.assertEqual(stored["image_storage"]["object_name"], "receipts/home-test/2026/12/a.jpg")

    def test_edit_of_a_missing_receipt_is_refused(self):
        with self.assertRaises(ReceiptNotFoundError):
            update_receipt("home-test", "nope", self._edit(), self._editor())
        self.assertNotIn(_receipt_path("nope"), self.store.documents)

    def test_edit_that_overlaps_a_delete_does_not_bring_the_receipt_back(self):
        # 端末Aが編集を保存する直前（内容を読んだ後、書き込む前）に、端末Bが同じ記録を削除した。
        self._put("r1", NOW - timedelta(days=1), store="古い店")
        original_get = FakeDocument.get
        state = {"deleted": False}

        def get_then_delete(document, transaction=None):
            snapshot = original_get(document, transaction)
            if document.path == _receipt_path("r1") and not state["deleted"]:
                state["deleted"] = True
                delete_receipt("home-test", "r1")
            return snapshot

        with patch.object(FakeDocument, "get", get_then_delete):
            with self.assertRaises(ReceiptNotFoundError):
                update_receipt("home-test", "r1", self._edit(), self._editor())

        # 消えた記録を作り直さない。「消した印」だけが残る。
        self.assertNotIn(_receipt_path("r1"), self.store.documents)
        self.assertIn(_tombstone_path("r1"), self.store.documents)
        changes = list_receipt_changes("home-test", NOW - timedelta(hours=1))
        self.assertEqual((changes["receipts"], changes["deleted_ids"]), ([], ["r1"]))

    def test_edit_overtaken_by_a_delete_right_after_the_write_is_reported_as_gone(self):
        # 端末Aの編集が書き込まれた直後（結果を読み直す前）に、端末Bが同じ記録を削除した。
        self._put("r1", NOW - timedelta(days=1), store="古い店")
        original_update = FakeDocument.update
        state = {"deleted": False}

        def update_then_delete(document, data):
            original_update(document, data)
            if document.path == _receipt_path("r1") and not state["deleted"]:
                state["deleted"] = True
                delete_receipt("home-test", "r1")

        with patch.object(FakeDocument, "update", update_then_delete):
            # 中身のない記録を「更新できた」と返さない（画面に、店名も金額もない記録が残ってしまう）。
            with self.assertRaises(ReceiptNotFoundError):
                update_receipt("home-test", "r1", self._edit(), self._editor())

        self.assertTrue(state["deleted"])
        self.assertNotIn(_receipt_path("r1"), self.store.documents)
        self.assertIn(_tombstone_path("r1"), self.store.documents)

    def test_bulk_rename_reports_how_many_receipts_it_read(self):
        for index in range(5):
            name = "牛乳" if index < 2 else "卵"
            self._put(f"r{index}", NOW - timedelta(days=2), items=[{"name": name, "category": "その他"}])

        result = update_item_master(
            "home-test", ItemMasterUpdate(old_name="牛乳", new_name="低脂肪乳", category="食費"), self._editor()
        )

        # 書き換えたのは2件でも、探すために5件すべてを読んでいる。
        self.assertEqual(result, {"affected_receipts": 2, "scanned_receipts": 5})
        self.assertEqual(self.store.documents[_receipt_path("r0")]["items"], [{"name": "低脂肪乳", "category": "食費"}])
        self.assertEqual(self.store.documents[_receipt_path("r0")]["updated_at"], NOW)
        self.assertEqual(self.store.documents[_receipt_path("r4")]["items"], [{"name": "卵", "category": "その他"}])

        nothing = update_item_master(
            "home-test", ItemMasterUpdate(old_name="ない品", new_name="別の品", category="食費"), self._editor()
        )
        self.assertEqual(nothing, {"affected_receipts": 0, "scanned_receipts": 5})


class SyncEndpointTests(unittest.TestCase):
    def setUp(self):
        self.client = TestClient(app)

    @patch("app.api.endpoints.list_receipt_changes")
    @patch("app.api.endpoints.list_receipts")
    def test_since_returns_only_changes(self, list_receipts, list_changes):
        list_changes.return_value = {"receipts": [{"id": "r9"}], "deleted_ids": ["r1", "r2"]}
        since = (datetime.now(timezone.utc) - timedelta(minutes=30)).isoformat()

        response = self.client.get("/api/receipts", headers={"X-Sync-Since": since})

        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertEqual(payload["mode"], "delta")
        self.assertEqual(payload["receipts"], [{"id": "r9"}])
        self.assertEqual(payload["deleted_ids"], ["r1", "r2"])
        list_receipts.assert_not_called()
        household_id, since_at = list_changes.call_args.args
        self.assertEqual(since_at, datetime.fromisoformat(since))
        # 次回の起点は「今」より少し前。読み込み中の書き込みを次回に拾うため。
        next_cursor = datetime.fromisoformat(payload["cursor"])
        self.assertLess(next_cursor, datetime.now(timezone.utc))
        self.assertGreater(next_cursor, datetime.fromisoformat(since))

    @patch("app.api.endpoints.list_receipt_changes")
    def test_cursor_is_also_accepted_in_the_address(self, list_changes):
        list_changes.return_value = {"receipts": [], "deleted_ids": []}
        since = (datetime.now(timezone.utc) - timedelta(minutes=30)).isoformat()
        response = self.client.get("/api/receipts", params={"since": since})
        self.assertEqual(response.json()["mode"], "delta")

    def test_browser_may_send_the_cursor_header_from_the_app_origin(self):
        response = self.client.options("/api/receipts", headers={
            "Origin": "https://example.com",
            "Access-Control-Request-Method": "GET",
            "Access-Control-Request-Headers": "authorization,x-household-id,x-sync-since",
        })
        self.assertEqual(response.status_code, 200)
        self.assertIn("x-sync-since", response.headers["access-control-allow-headers"].lower())
        self.assertEqual(response.headers["access-control-max-age"], "7200")

    @patch("app.api.endpoints.list_receipt_changes")
    @patch("app.api.endpoints.list_receipts")
    def test_no_cursor_returns_everything_with_a_cursor(self, list_receipts, list_changes):
        list_receipts.return_value = [{"id": "r1"}, {"id": "r2"}]

        response = self.client.get("/api/receipts")

        payload = response.json()
        self.assertEqual(payload["mode"], "full")
        self.assertEqual(payload["count"], 2)
        self.assertNotIn("deleted_ids", payload)
        self.assertTrue(payload["cursor"])
        list_changes.assert_not_called()

    @patch("app.api.endpoints.list_receipt_changes")
    @patch("app.api.endpoints.list_receipts")
    def test_unusable_cursor_falls_back_to_everything(self, list_receipts, list_changes):
        list_receipts.return_value = []
        for since in ["garbage", "2020-01-01T00:00:00+00:00", "2999-01-01T00:00:00+00:00"]:
            response = self.client.get("/api/receipts", headers={"X-Sync-Since": since})
            self.assertEqual(response.json()["mode"], "full", since)
        list_changes.assert_not_called()

    @patch("app.api.endpoints.download_receipt_image")
    @patch("app.api.endpoints.get_receipt")
    def test_photos_are_not_left_in_the_browser_cache_for_long(self, get_receipt, download):
        # ブラウザー自体のキャッシュはログアウトしても消せないため、長く残させない。
        get_receipt.return_value = {"image_storage": {"object_name": "receipts/family-main/2026/08/test.jpg"}}
        download.return_value = (b"jpeg", "image/jpeg")

        for params in ({}, {"v": "abc123"}):
            response = self.client.get("/api/receipts/r1/image", params=params)
            self.assertEqual(response.status_code, 200)
            cache_control = response.headers["cache-control"]
            self.assertIn("private", cache_control)
            self.assertNotIn("immutable", cache_control)
            max_age = int(cache_control.split("max-age=")[1].split(",")[0])
            self.assertLessEqual(max_age, 3600)


# ===== 応答の圧縮 =====
class CompressionTests(unittest.TestCase):
    def setUp(self):
        self.client = TestClient(app)

    @patch("app.api.endpoints.list_receipts")
    def test_large_record_list_is_compressed(self, list_receipts):
        receipts = [
            {"id": f"r{index}", "store": "マルエツ 鹿島田店", "date": "2026-12-01T18:30:00",
             "items": [{"name": "牛乳 1L", "price": 228, "quantity": 1, "category": "食費", "line_total": 228}]}
            for index in range(300)
        ]
        list_receipts.return_value = receipts

        with self.client.stream("GET", "/api/receipts", headers={"Accept-Encoding": "gzip", "Origin": "https://example.com"}) as response:
            raw = b"".join(response.iter_raw())
            self.assertEqual(response.headers["content-encoding"], "gzip")
            self.assertIn("Accept-Encoding", response.headers["vary"])
            self.assertEqual(int(response.headers["content-length"]), len(raw))

        decoded = json.loads(gzip.decompress(raw))
        self.assertEqual(decoded["count"], 300)
        plain_size = len(json.dumps(decoded, ensure_ascii=False).encode("utf-8"))
        self.assertLess(len(raw), plain_size / 5)

    def test_small_response_is_left_alone(self):
        response = self.client.get("/api/health", headers={"Accept-Encoding": "gzip"})
        self.assertEqual(response.status_code, 200)
        self.assertNotIn("content-encoding", response.headers)
        self.assertEqual(response.json()["status"], "ok")

    @patch("app.api.endpoints.download_receipt_image")
    @patch("app.api.endpoints.get_receipt")
    def test_photos_are_not_compressed_again(self, get_receipt, download):
        get_receipt.return_value = {"image_storage": {"object_name": "receipts/family-main/2026/08/test.jpg"}}
        download.return_value = (b"\xff\xd8" + b"0" * 5000, "image/jpeg")
        response = self.client.get("/api/receipts/r1/image", headers={"Accept-Encoding": "gzip"})
        self.assertNotIn("content-encoding", response.headers)
        self.assertEqual(len(response.content), 5002)

    @patch("app.api.endpoints.list_receipts")
    def test_client_without_gzip_gets_plain_json(self, list_receipts):
        list_receipts.return_value = [{"id": f"r{index}", "memo": "x" * 50} for index in range(100)]
        response = self.client.get("/api/receipts", headers={"Accept-Encoding": "identity"})
        self.assertNotIn("content-encoding", response.headers)
        self.assertEqual(response.json()["count"], 100)


# ===== Googleの証明書を使い回す =====
class _FakeTransportResponse:
    def __init__(self, status=200, data=b'{"kid": "cert"}', headers=None):
        self.status = status
        self.data = data
        self.headers = headers or {"Cache-Control": "public, max-age=19000"}


class _CountingTransport:
    def __init__(self, responses=None):
        self.calls = 0
        self.responses = list(responses or [])

    def __call__(self, url, method="GET", **kwargs):
        self.calls += 1
        self.kwargs = kwargs
        if self.responses:
            response = self.responses.pop(0)
            if isinstance(response, Exception):
                raise response
            return response
        return _FakeTransportResponse()


CERTS_URL = "https://www.googleapis.com/oauth2/v1/certs"


class CertificateCacheTests(unittest.TestCase):
    def test_certificates_are_fetched_once_for_many_requests(self):
        underlying = _CountingTransport()
        transport = CachingCertsTransport(lambda: underlying)
        for _ in range(50):
            self.assertEqual(transport(CERTS_URL).data, b'{"kid": "cert"}')
        self.assertEqual(underlying.calls, 1)

    def test_expired_copy_is_refreshed(self):
        underlying = _CountingTransport()
        transport = CachingCertsTransport(lambda: underlying)
        transport(CERTS_URL)
        transport._expires_at[CERTS_URL] = 0.0
        transport(CERTS_URL)
        self.assertEqual(underlying.calls, 2)

    def test_previous_copy_is_used_when_google_cannot_be_reached(self):
        underlying = _CountingTransport([
            _FakeTransportResponse(data=b'{"kid": "old"}'),
            google_exceptions.TransportError("network down"),
            _FakeTransportResponse(status=503, data=b""),
        ])
        transport = CachingCertsTransport(lambda: underlying)
        transport(CERTS_URL)
        transport._expires_at[CERTS_URL] = 0.0
        self.assertEqual(transport(CERTS_URL).data, b'{"kid": "old"}')
        self.assertEqual(underlying.calls, 2)
        # 失敗の直後は取り直さない（Google側が不調のあいだ、すべてのリクエストが順番に待たされるのを防ぐ）。
        for _ in range(20):
            self.assertEqual(transport(CERTS_URL).data, b'{"kid": "old"}')
        self.assertEqual(underlying.calls, 2)
        # 間隔が過ぎたら、もう一度だけ試す。エラーの返事でも前回の証明書を使い、また間隔を空ける。
        transport._expires_at[CERTS_URL] = 0.0
        self.assertEqual(transport(CERTS_URL).data, b'{"kid": "old"}')
        self.assertEqual(transport(CERTS_URL).data, b'{"kid": "old"}')
        self.assertEqual(underlying.calls, 3)

    def test_certificate_fetch_does_not_wait_long(self):
        # 既定の待ち時間（120秒）のままだと、Google側が不調のときに処理用の枠が長くふさがる。
        underlying = _CountingTransport()
        transport = CachingCertsTransport(lambda: underlying)
        transport(CERTS_URL)
        self.assertEqual(underlying.kwargs.get("timeout"), auth_module.GOOGLE_CERTS_FETCH_TIMEOUT_SECONDS)
        self.assertLessEqual(auth_module.GOOGLE_CERTS_FETCH_TIMEOUT_SECONDS, 10)

    def test_first_fetch_failure_is_not_hidden(self):
        transport = CachingCertsTransport(lambda: _CountingTransport([google_exceptions.TransportError("down")]))
        with self.assertRaises(google_exceptions.TransportError):
            transport(CERTS_URL)

    def test_forced_refresh_is_rate_limited(self):
        transport = CachingCertsTransport(lambda: _CountingTransport())
        self.assertTrue(transport.expire_for_unknown_key())
        self.assertFalse(transport.expire_for_unknown_key())

    def test_unknown_key_triggers_one_retry_with_fresh_certificates(self):
        calls = []

        def fake_verify(token, transport, audience, clock_skew_in_seconds=0):
            calls.append(token)
            if len(calls) == 1:
                raise ValueError("Certificate for key id abc not found.")
            return {"sub": "user-1"}

        fresh = CachingCertsTransport(lambda: _CountingTransport())
        with patch.object(auth_module, "_certs_transport", fresh), \
                patch.object(auth_module.google_id_token, "verify_oauth2_token", side_effect=fake_verify):
            self.assertEqual(auth_module._verify_google_id_token("token"), {"sub": "user-1"})
        self.assertEqual(len(calls), 2)

    def test_other_invalid_tokens_are_not_retried(self):
        calls = []

        def fake_verify(token, transport, audience, clock_skew_in_seconds=0):
            calls.append(token)
            raise ValueError("Token expired")

        with patch.object(auth_module.google_id_token, "verify_oauth2_token", side_effect=fake_verify):
            with self.assertRaises(ValueError):
                auth_module._verify_google_id_token("token")
        self.assertEqual(len(calls), 1)

    def test_wrong_issuer_is_reported_as_invalid_login_not_outage(self):
        client = TestClient(app)
        with patch.object(settings, "AUTH_REQUIRED", True), \
                patch.object(settings, "GOOGLE_OAUTH_CLIENT_ID", "client-id"), \
                patch.object(auth_module, "_verify_google_id_token", side_effect=google_exceptions.GoogleAuthError("Wrong issuer")):
            response = client.get("/api/auth/me", headers={"Authorization": "Bearer forged"})
        self.assertEqual(response.status_code, 401)

    def test_certificate_outage_is_reported_as_temporary(self):
        client = TestClient(app)
        with patch.object(settings, "AUTH_REQUIRED", True), \
                patch.object(settings, "GOOGLE_OAUTH_CLIENT_ID", "client-id"), \
                patch.object(auth_module, "_verify_google_id_token", side_effect=google_exceptions.TransportError("down")):
            response = client.get("/api/auth/me", headers={"Authorization": "Bearer token"})
        self.assertEqual(response.status_code, 503)


# ===== 家計簿の名前の保持と、メンバー一覧 =====
class HouseholdLookupTests(unittest.TestCase):
    def setUp(self):
        tenant_service.clear_household_cache()
        self.addCleanup(tenant_service.clear_household_cache)
        self.client = FakeClient()
        self.store = self.client.store
        self.store.documents[("households", "home-a")] = {"name": "Aの家計簿", "owner_subject": "user-1"}
        self.store.documents[("platform_users", "user-1")] = {
            "email": "user1@example.com", "name": "User One", "picture": "", "status": "active",
            "is_admin": False, "memberships": {"home-a": "owner"}, "default_household_id": "home-a",
            "last_login_at": datetime.now(timezone.utc),
        }
        patcher = patch("app.services.tenant_service._firestore_client", return_value=self.client)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _authorize(self):
        identity = AuthenticatedUser(subject="user-1", email="user1@example.com", name="User One")
        with patch.object(settings, "AUTH_REQUIRED", True):
            return tenant_service.authorize_identity(identity, "home-a")

    def test_household_name_is_not_read_again_on_every_request(self):
        first = self._authorize()
        reads_after_first = self.store.document_reads
        second = self._authorize()
        self.assertEqual(first.household_name, "Aの家計簿")
        self.assertEqual(second.household_name, "Aの家計簿")
        # 1回目: 利用者 + 家計簿。2回目: 利用者だけ。
        self.assertEqual(reads_after_first, 2)
        self.assertEqual(self.store.document_reads - reads_after_first, 1)

    def test_permissions_are_still_read_every_time(self):
        self._authorize()
        # 別の操作でメンバーから外された直後を再現する。
        self.store.documents[("platform_users", "user-1")]["memberships"] = {}
        from fastapi import HTTPException
        with self.assertRaises(HTTPException) as raised:
            self._authorize()
        self.assertEqual(raised.exception.status_code, 403)

    def test_member_list_reads_only_this_household(self):
        for index in range(200):
            self.store.documents[("platform_users", f"stranger-{index}")] = {
                "email": f"s{index}@example.com", "status": "active", "memberships": {f"home-s{index}": "owner"},
            }
        self.store.documents[("platform_users", "user-2")] = {
            "email": "user2@example.com", "name": "User Two", "status": "active",
            "memberships": {"home-a": "member", "home-b": "owner"},
        }
        owner = self._authorize()
        self.store.queries.clear()

        result = tenant_service.list_household_members(owner)

        self.assertEqual(sorted(member["subject"] for member in result["members"]), ["user-1", "user-2"])
        users_query = next(query for query in self.store.queries if query[0] == ("platform_users",))
        self.assertEqual(users_query[1], [("memberships.`home-a`", ">", "")])

    def test_member_list_still_works_if_the_query_is_rejected(self):
        owner = self._authorize()
        original_where = FakeCollection.where

        def failing_where(collection, field, op, value):
            if field.startswith("memberships."):
                raise RuntimeError("index not ready")
            return original_where(collection, field, op, value)

        with patch.object(FakeCollection, "where", failing_where):
            result = tenant_service.list_household_members(owner)
        self.assertEqual([member["subject"] for member in result["members"]], ["user-1"])


class InvitationTests(unittest.TestCase):
    """招待は、返事待ちの数に上限がある。メンバー一覧は、返事待ちの招待だけを読む。"""

    def setUp(self):
        tenant_service.clear_household_cache()
        self.addCleanup(tenant_service.clear_household_cache)
        self.client = FakeClient()
        self.store = self.client.store
        self.store.documents[("households", "home-a")] = {"name": "Aの家計簿", "owner_subject": "user-1"}
        self.store.documents[("platform_users", "user-1")] = {
            "email": "user1@example.com", "name": "User One", "status": "active",
            "memberships": {"home-a": "owner"}, "default_household_id": "home-a",
        }
        patcher = patch("app.services.tenant_service._firestore_client", return_value=self.client)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.owner = AuthenticatedUser(
            subject="user-1", email="user1@example.com", name="User One",
            household_id="home-a", household_name="Aの家計簿", household_role="owner",
        )
        app.dependency_overrides[require_authorized_user] = lambda: self.owner
        self.addCleanup(app.dependency_overrides.clear)
        self.api = TestClient(app)

    def _invitation(self, index, status="pending", household="home-a"):
        self.store.documents[("household_invitations", f"inv-{household}-{status}-{index}")] = {
            "household_id": household, "email": f"guest{index}@example.com", "status": status, "role": "member",
        }

    def _stored(self, status):
        return [
            data for path, data in self.store.documents.items()
            if path[0] == "household_invitations" and data.get("household_id") == "home-a" and data.get("status") == status
        ]

    @patch("app.api.endpoints._record_activity_safely", new_callable=AsyncMock)
    def test_inviting_answers_with_the_invitation(self, record):
        # 以前は、招待は保存されるのに、返事を画面へ送れずサーバーエラーになっていた。
        response = self.api.post("/api/household/invitations", json={"email": "Friend@Example.com"})

        self.assertEqual(response.status_code, 201)
        invitation = response.json()["invitation"]
        self.assertEqual((invitation["email"], invitation["status"]), ("friend@example.com", "pending"))
        self.assertIsInstance(invitation["created_at"], str)
        self.assertEqual(len(self._stored("pending")), 1)
        # 一覧にも出る。
        listed = self.api.get("/api/household/members").json()
        self.assertEqual([item["email"] for item in listed["invitations"]], ["friend@example.com"])

    @patch("app.api.endpoints._record_activity_safely", new_callable=AsyncMock)
    def test_inviting_someone_who_already_uses_the_app_waits_for_consent(self, record):
        self.store.documents[("platform_users", "user-2")] = {
            "email": "friend@example.com", "status": "active", "memberships": {"home-b": "owner"},
        }
        response = self.api.post("/api/household/invitations", json={"email": "friend@example.com"})

        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.json()["invitation"]["status"], "pending")
        self.assertNotIn("home-a", self.store.documents[("platform_users", "user-2")]["memberships"])

    def test_member_list_reads_only_invitations_still_waiting(self):
        for index in range(300):
            self._invitation(index, "cancelled")
        for index in range(40):
            self._invitation(index, "accepted")
        for index in range(3):
            self._invitation(index, "pending")
        self._invitation(1, "pending", household="home-other")
        self.store.queries.clear()
        self.store.stream_reads = 0

        result = tenant_service.list_household_members(self.owner)

        self.assertEqual(len(result["invitations"]), 3)
        query = next(query for query in self.store.queries if query[0] == ("household_invitations",))
        self.assertEqual(query[1], [("household_id", "==", "home-a"), ("status", "==", "pending")])
        # 読んだのは、メンバー1人と返事待ちの招待3件だけ。
        self.assertEqual(self.store.stream_reads, 4)

    def test_member_list_never_reads_more_than_the_ceiling(self):
        for index in range(60):
            self._invitation(index, "pending")
        self.store.stream_reads = 0
        result = tenant_service.list_household_members(self.owner)
        self.assertEqual(len(result["invitations"]), tenant_service.MAX_PENDING_INVITATIONS)
        self.assertEqual(self.store.stream_reads, 1 + tenant_service.MAX_PENDING_INVITATIONS)

    def test_waiting_invitations_are_limited(self):
        from fastapi import HTTPException

        for index in range(tenant_service.MAX_PENDING_INVITATIONS):
            tenant_service.invite_household_member(f"guest{index}@example.com", self.owner)
        self.assertEqual(len(self._stored("pending")), tenant_service.MAX_PENDING_INVITATIONS)

        with self.assertRaises(HTTPException) as refused:
            tenant_service.invite_household_member("one-too-many@example.com", self.owner)
        self.assertEqual(refused.exception.status_code, 400)
        self.assertIn("返事待ちの招待", refused.exception.detail)
        self.assertEqual(len(self._stored("pending")), tenant_service.MAX_PENDING_INVITATIONS)

        # 同じ宛先への招待のやり直しは、新しい招待として数えない。
        again = tenant_service.invite_household_member("guest3@example.com", self.owner)
        self.assertEqual(again["status"], "pending")
        # すでに利用中の人でも承認制なので返事待ち扱いになり、上限に達しているときは追加できない。
        self.store.documents[("platform_users", "user-9")] = {
            "email": "active@example.com", "status": "active", "memberships": {"home-9": "owner"},
        }
        with self.assertRaises(HTTPException) as still_full:
            tenant_service.invite_household_member("active@example.com", self.owner)
        self.assertEqual(still_full.exception.status_code, 400)
        # 取り消せば、また招待できる。
        first = next(path[1] for path, data in self.store.documents.items()
                     if path[0] == "household_invitations" and data.get("email") == "guest0@example.com")
        tenant_service.cancel_invitation(first, self.owner)
        self.assertEqual(tenant_service.invite_household_member("one-too-many@example.com", self.owner)["status"], "pending")

    @patch("app.api.endpoints._record_activity_safely", new_callable=AsyncMock)
    def test_opening_the_member_list_is_recorded_as_usage(self, record):
        for index in range(3):
            self._invitation(index, "pending")
        response = self.api.get("/api/household/members")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(record.await_args.args[0], "home-a")
        self.assertEqual(record.await_args.kwargs["firestore_reads"], 4)


# ===== 利用量のまとめ書き =====
class _RecordingBatch:
    def __init__(self, client):
        self._client = client
        self.operations = []

    def set(self, reference, data, merge=False):
        self.operations.append((reference, data, merge))

    def commit(self):
        if self._client.fail_commits:
            raise RuntimeError("firestore unavailable")
        self._client.committed.append(self.operations)


class _RecordingClient:
    def __init__(self):
        self.committed = []
        self.fail_commits = False

    def batch(self):
        return _RecordingBatch(self)

    def collection(self, name):
        return FakeCollection(FakeStore(), (name,))


def _increment(operations, field):
    return sum(data[field].value for _, data, _ in operations if field in data)


class ActivityBufferTests(unittest.TestCase):
    def setUp(self):
        billing_service.clear_cloud_activity_buffer()
        self.addCleanup(billing_service.clear_cloud_activity_buffer)
        self.client = _RecordingClient()
        for target, value in [
            ("app.services.billing_service._firestore_client", self.client),
        ]:
            patcher = patch(target, return_value=value)
            patcher.start()
            self.addCleanup(patcher.stop)
        enabled = patch.object(settings, "BILLING_ENABLED", True)
        enabled.start()
        self.addCleanup(enabled.stop)

    def test_requests_are_written_together_not_one_by_one(self):
        limit = billing_service.ACTIVITY_FLUSH_MAX_EVENTS
        for _ in range(limit - 1):
            billing_service.record_cloud_activity("home-a", duration_ms=10, firestore_reads=3)
        self.assertEqual(self.client.committed, [])

        billing_service.record_cloud_activity("home-a", duration_ms=10, firestore_reads=3)

        self.assertEqual(len(self.client.committed), 1)
        operations = self.client.committed[0]
        self.assertEqual(_increment(operations, "api_requests"), limit)
        self.assertEqual(_increment(operations, "cloud_run_ms"), 10 * limit)
        self.assertEqual(_increment(operations, "firestore_reads_estimate"), 3 * limit)
        # 利用量の保存そのものの書き込みは、まとめ書き1回につき1回だけ数える。
        self.assertEqual(_increment(operations, "firestore_writes_estimate"), 1)
        self.assertEqual(billing_service.pending_cloud_activity(), 0)

    def test_quiet_household_is_written_after_the_interval(self):
        with patch("app.services.billing_service.time.monotonic", return_value=1000.0):
            billing_service.record_cloud_activity("home-a", firestore_reads=1)
        self.assertEqual(self.client.committed, [])
        later = 1000.0 + billing_service.ACTIVITY_FLUSH_INTERVAL_SECONDS + 1
        with patch("app.services.billing_service.time.monotonic", return_value=later):
            billing_service.record_cloud_activity("home-a", firestore_reads=1)
        self.assertEqual(len(self.client.committed), 1)
        self.assertEqual(_increment(self.client.committed[0], "api_requests"), 2)

    def test_another_request_writes_out_idle_households(self):
        with patch("app.services.billing_service.time.monotonic", return_value=1000.0):
            billing_service.record_cloud_activity("home-idle", firestore_reads=7)
        later = 1000.0 + billing_service.ACTIVITY_FLUSH_INTERVAL_SECONDS + 1
        with patch("app.services.billing_service.time.monotonic", return_value=later):
            billing_service.record_cloud_activity("home-busy", firestore_reads=1)
        self.assertEqual(len(self.client.committed), 1)
        self.assertEqual(_increment(self.client.committed[0], "firestore_reads_estimate"), 7)
        self.assertEqual(billing_service.pending_cloud_activity(), 1)

    def test_shutdown_writes_everything_that_is_left(self):
        billing_service.record_cloud_activity("home-a", firestore_reads=2)
        billing_service.record_cloud_activity("home-b", firestore_reads=5)
        self.assertEqual(billing_service.flush_cloud_activity(), 2)
        self.assertEqual(_increment(self.client.committed[0], "firestore_reads_estimate"), 7)
        self.assertEqual(billing_service.pending_cloud_activity(), 0)
        self.assertEqual(billing_service.flush_cloud_activity(), 0)

    def test_failed_write_keeps_the_usage_for_the_next_attempt(self):
        billing_service.record_cloud_activity("home-a", firestore_reads=2)
        self.client.fail_commits = True
        with self.assertRaises(billing_service.BillingStorageError):
            billing_service.flush_cloud_activity()
        self.assertEqual(billing_service.pending_cloud_activity(), 1)

        self.client.fail_commits = False
        billing_service.flush_cloud_activity()
        self.assertEqual(_increment(self.client.committed[0], "firestore_reads_estimate"), 2)

    def test_storage_change_is_written_immediately(self):
        with patch("app.services.billing_service._load_or_initialize_storage_state", return_value=({}, False)):
            billing_service.record_cloud_activity("home-a", firestore_deletes=1, storage_bytes_delta=-4000)
        self.assertEqual(len(self.client.committed), 1)
        operations = self.client.committed[0]
        self.assertEqual(_increment(operations, "storage_bytes_deleted"), 4000)
        self.assertEqual(_increment(operations, "storage_bytes_current"), -4000)

    def test_nothing_is_kept_when_billing_is_off(self):
        with patch.object(settings, "BILLING_ENABLED", False):
            billing_service.record_cloud_activity("home-a", firestore_reads=2)
        self.assertEqual(billing_service.pending_cloud_activity(), 0)

    def test_months_are_kept_apart(self):
        with patch("app.services.billing_service.current_period", return_value="2026-11"):
            billing_service.record_cloud_activity("home-a", firestore_reads=1)
        with patch("app.services.billing_service.current_period", return_value="2026-12"):
            billing_service.record_cloud_activity("home-a", firestore_reads=1)
        self.assertEqual(billing_service.pending_cloud_activity(), 2)
        billing_service.flush_cloud_activity()
        periods = sorted(data["period"] for _, data, _ in self.client.committed[0])
        self.assertEqual(periods, ["2026-11", "2026-12"])


class AdminSummaryTests(unittest.TestCase):
    def test_household_list_reuses_what_it_already_read(self):
        store = FakeStore()
        for index in range(30):
            store.documents[("households", f"home-{index:02d}")] = {"name": f"家計簿{index}", "owner_email": ""}
        client = FakeClient(store)
        seen = []

        def fake_summary(household_id, period="", *, household=None):
            seen.append((household_id, period, household))
            return {"household": {"id": household_id}, "costs": {"estimated_cost_jpy": float(household_id[-2:])}}

        with patch.object(settings, "BILLING_ENABLED", True), \
                patch.object(settings, "MONTHLY_ANALYSIS_IMAGE_LIMIT", 300), \
                patch("app.services.billing_service._firestore_client", return_value=client), \
                patch("app.services.billing_service.get_household_summary", side_effect=fake_summary):
            result = billing_service.list_household_summaries("2026-12")

        self.assertEqual(len(result["households"]), 30)
        # 費用のかかっている家計簿が上に来る。
        self.assertEqual(result["households"][0]["household"]["id"], "home-29")
        self.assertEqual(result["total_estimated_cost_jpy"], float(sum(range(30))))
        self.assertEqual(result["image_limit_default"], 300)
        self.assertEqual(len(seen), 30)
        self.assertTrue(all(period == "2026-12" and household is not None for _, period, household in seen))
        # 家計簿の一覧を1回読むだけで、家計簿ごとに読み直さない。
        self.assertEqual(store.document_reads, 0)
        # 請求のための合計は、もう返さない。
        for removed in ("total_payment_amount_jpy", "total_outstanding_balance_jpy"):
            self.assertNotIn(removed, result)

    def test_list_is_empty_when_usage_is_not_recorded(self):
        with patch.object(settings, "BILLING_ENABLED", False), \
                patch.object(settings, "MONTHLY_ANALYSIS_IMAGE_LIMIT", 300):
            result = billing_service.list_household_summaries("2026-12")
        self.assertEqual(result, {
            "period": "2026-12",
            "households": [],
            "total_estimated_cost_jpy": 0,
            "image_limit_default": 300,
        })


class UsageSummaryTests(unittest.TestCase):
    """利用状況（AI読み取りの枚数と費用の目安）。請求・精算の情報は持たない。"""

    def setUp(self):
        billing_service.clear_cloud_activity_buffer()
        self.addCleanup(billing_service.clear_cloud_activity_buffer)
        self.store = FakeStore()
        for item in (
            patch.object(settings, "BILLING_ENABLED", True),
            patch.object(settings, "MONTHLY_ANALYSIS_IMAGE_LIMIT", 300),
            patch.object(settings, "BILLING_USD_JPY_RATE", 150.0),
            patch("app.services.billing_service._firestore_client", return_value=FakeClient(self.store)),
            patch("app.services.billing_service.current_period", return_value="2026-12"),
        ):
            item.start()
            self.addCleanup(item.stop)
        self._household("home-01", name="テスト家", owner_email="owner@example.com")

    def _household(self, household_id, stored_bytes=0, **data):
        self.store.documents[("households", household_id)] = dict(data)
        self.store.documents[("households", household_id, "billing_state", "current")] = {
            "storage_bytes_current": stored_bytes,
        }

    def _usage(self, household_id, period, **data):
        self.store.documents[("households", household_id, "usage_periods", period)] = {"period": period, **data}

    @staticmethod
    def _storage_cost(stored_bytes):
        return billing_service.calculate_costs({}, {"storage_bytes_current": stored_bytes})["components_jpy"]["storage"]

    def test_summary_shows_usage_and_cost_but_nothing_to_pay(self):
        self._usage("home-01", "2026-12", quota_images=12, images=11, ai_requests=11, ai_cost_usd=0.01, total_tokens=5000)
        summary = billing_service.get_household_summary("home-01")
        self.assertEqual(summary["period"], "2026-12")
        self.assertEqual(summary["household"], {"id": "home-01", "name": "テスト家", "owner_email": "owner@example.com"})
        self.assertEqual(summary["usage"]["images"], 11)
        self.assertEqual(summary["analysis_quota"], {"limit": 300, "used": 12, "remaining": 288})
        self.assertEqual(summary["image_limit"], {"default": 300, "household": None})
        self.assertEqual(summary["costs"]["components_jpy"]["ai"], 1.5)
        self.assertEqual(summary["costs"]["estimated_cost_jpy"], 1.5)
        self.assertEqual(sorted(summary["costs"]), ["components_jpy", "estimated_cost_jpy", "usd_jpy_rate"])
        # 請求や精算のための情報（残高・支払い先）は返さない。
        for removed in ("balance", "payment"):
            self.assertNotIn(removed, summary)

    def test_this_month_does_not_read_the_other_months(self):
        for year in (2025, 2026):
            for month in range(1, 13):
                self._usage("home-01", f"{year}-{month:02d}", images=1, storage_bytes_added=1000)
        self.store.document_reads = 0
        billing_service.get_household_summary("home-01")
        # 家計簿・今月の記録・現在の状態の3件だけ。記録のある月の数だけ読むことはしない。
        self.assertEqual(self.store.document_reads, 3)
        self.assertEqual(self.store.queries, [])

        # 家計簿の内容を渡された場合（管理者の一覧）は、家計簿を読み直さない。
        self.store.document_reads = 0
        billing_service.get_household_summary("home-01", household={"name": "テスト家"})
        self.assertEqual(self.store.document_reads, 2)

    def test_past_month_is_costed_with_the_photos_stored_at_that_time(self):
        self._household("home-01", stored_bytes=5_500_000_000, name="テスト家")
        self._usage("home-01", "2026-10", storage_bytes_added=1_000_000_000)
        self._usage("home-01", "2026-11", storage_bytes_added=2_000_000_000)
        self._usage("home-01", "2026-12", storage_bytes_added=3_000_000_000, storage_bytes_deleted=500_000_000)
        october = billing_service.get_household_summary("home-01", "2026-10")
        november = billing_service.get_household_summary("home-01", "2026-11")
        december = billing_service.get_household_summary("home-01", "2026-12")
        self.assertEqual(october["costs"]["components_jpy"]["storage"], self._storage_cost(1_000_000_000))
        self.assertEqual(november["costs"]["components_jpy"]["storage"], self._storage_cost(3_000_000_000))
        self.assertEqual(december["costs"]["components_jpy"]["storage"], self._storage_cost(5_500_000_000))
        self.assertGreater(self._storage_cost(1_000_000_000), 0)

    def test_month_without_any_record_costs_nothing(self):
        summary = billing_service.get_household_summary("home-01", "2026-03")
        self.assertEqual(summary["costs"]["estimated_cost_jpy"], 0)
        self.assertEqual(summary["analysis_quota"], {"limit": 300, "used": 0, "remaining": 300})

    def test_unknown_household_is_reported(self):
        with self.assertRaises(billing_service.HouseholdNotFound):
            billing_service.get_household_summary("nobody")

    def test_household_without_a_limit_is_shown_as_such(self):
        self.store.documents[("households", "home-01")]["monthly_image_limit"] = 0
        self._usage("home-01", "2026-12", quota_images=7, images=7)
        summary = billing_service.get_household_summary("home-01")
        self.assertIsNone(summary["analysis_quota"])
        self.assertEqual(summary["image_limit"], {"default": 300, "household": 0})
        self.assertEqual(summary["usage"]["images"], 7)

    def test_mistyped_household_limit_is_treated_as_not_set(self):
        for wrong in (True, "abc", -3, float("nan"), 0.5, -0.5):
            with self.subTest(wrong=wrong):
                self.store.documents[("households", "home-01")]["monthly_image_limit"] = wrong
                summary = billing_service.get_household_summary("home-01")
                self.assertEqual(summary["image_limit"], {"default": 300, "household": None})
                self.assertEqual(summary["analysis_quota"]["limit"], 300)

    def test_list_adds_up_the_real_summaries(self):
        self._household("home-02", name="となりの家", owner_email="next@example.com")
        self._usage("home-01", "2026-12", ai_cost_usd=0.01)
        self._usage("home-02", "2026-12", ai_cost_usd=0.03)
        result = billing_service.list_household_summaries("2026-12")
        self.assertEqual([item["household"]["id"] for item in result["households"]], ["home-02", "home-01"])
        self.assertEqual(result["total_estimated_cost_jpy"], 6.0)
        self.assertEqual(result["image_limit_default"], 300)

    def test_administrator_can_give_a_household_its_own_limit(self):
        admin = AuthenticatedUser(
            subject="admin-1",
            email="admin@example.com",
            is_admin=True,
            household_id="admin-home",
            household_name="管理者家計簿",
            household_role="owner",
        )
        self._usage("home-01", "2026-12", quota_images=40)
        summary = billing_service.set_household_image_limit("home-01", 50, admin=admin)
        saved = self.store.documents[("households", "home-01")]
        self.assertEqual(saved["monthly_image_limit"], 50)
        self.assertEqual(saved["image_limit_updated_by"], {"subject": "admin-1", "email": "admin@example.com"})
        self.assertEqual(saved["image_limit_updated_at"], NOW)
        # ほかの項目はそのまま残る。
        self.assertEqual(saved["name"], "テスト家")
        self.assertEqual(summary["image_limit"], {"default": 300, "household": 50})
        self.assertEqual(summary["analysis_quota"], {"limit": 50, "used": 40, "remaining": 10})

    def test_clearing_the_limit_returns_the_household_to_the_standard(self):
        self.store.documents[("households", "home-01")]["monthly_image_limit"] = 50
        summary = billing_service.set_household_image_limit("home-01", None)
        self.assertNotIn("monthly_image_limit", self.store.documents[("households", "home-01")])
        self.assertEqual(summary["image_limit"], {"default": 300, "household": None})
        self.assertEqual(summary["analysis_quota"]["limit"], 300)

    def test_limit_of_an_unknown_household_is_refused_without_creating_it(self):
        with self.assertRaises(billing_service.HouseholdNotFound):
            billing_service.set_household_image_limit("nobody", 50)
        self.assertNotIn(("households", "nobody"), self.store.documents)

    def test_limit_below_one_is_refused(self):
        for wrong in (0, -5):
            with self.subTest(wrong=wrong):
                with self.assertRaises(ValueError):
                    billing_service.set_household_image_limit("home-01", wrong)
        self.assertNotIn("monthly_image_limit", self.store.documents[("households", "home-01")])

    def test_database_trouble_while_saving_is_reported_as_temporary(self):
        with patch.object(FakeDocument, "update", side_effect=RuntimeError("unavailable")):
            with self.assertRaises(billing_service.BillingStorageError) as caught:
                billing_service.set_household_image_limit("home-01", 50)
        self.assertNotIsInstance(caught.exception, billing_service.HouseholdNotFound)
        self.assertNotIn("monthly_image_limit", self.store.documents[("households", "home-01")])

    def test_database_trouble_while_reading_is_reported_as_temporary(self):
        self._household("home-02", name="となりの家")
        message = "利用状況を読み込めませんでした。少し待ってからもう一度お試しください。"
        with self.assertLogs("app.services.billing_service", level="WARNING"):
            with patch.object(FakeDocument, "get", side_effect=RuntimeError("unavailable")):
                with self.assertRaises(billing_service.BillingStorageError) as one:
                    billing_service.get_household_summary("home-01")
                with self.assertRaises(billing_service.BillingStorageError) as every:
                    billing_service.list_household_summaries("2026-12")
            with patch.object(FakeQuery, "stream", side_effect=RuntimeError("unavailable")):
                with self.assertRaises(billing_service.BillingStorageError) as listing:
                    billing_service.list_household_summaries("2026-12")
        for caught in (one, every, listing):
            self.assertNotIsInstance(caught.exception, billing_service.HouseholdNotFound)
            self.assertEqual(str(caught.exception), message)

    def test_saved_limit_is_reported_as_saved_even_if_the_summary_cannot_be_read(self):
        # 保存のあとの読み取りだけが失敗した。上限はもう効いているので「保存できなかった」とは返さない。
        with self.assertLogs("app.services.billing_service", level="WARNING"):
            with patch.object(FakeDocument, "get", side_effect=RuntimeError("unavailable")):
                changed = billing_service.set_household_image_limit("home-01", 50)
                self.assertEqual(self.store.documents[("households", "home-01")]["monthly_image_limit"], 50)
                cleared = billing_service.set_household_image_limit("home-01", None)
        self.assertNotIn("monthly_image_limit", self.store.documents[("households", "home-01")])
        self.assertEqual(changed, {
            "period": "2026-12",
            "household": {"id": "home-01"},
            "image_limit": {"default": 300, "household": 50},
        })
        self.assertEqual(cleared["image_limit"], {"default": 300, "household": None})

    def test_database_trouble_is_answered_as_temporary_by_the_api(self):
        app.dependency_overrides[require_authorized_user] = lambda: AuthenticatedUser(
            subject="admin-1",
            email="admin@example.com",
            is_admin=True,
            household_id="home-01",
            household_name="テスト家",
            household_role="owner",
        )
        self.addCleanup(app.dependency_overrides.clear)
        http = TestClient(app, raise_server_exceptions=False)
        with self.assertLogs("app.services.billing_service", level="WARNING"):
            with patch.object(FakeDocument, "get", side_effect=RuntimeError("unavailable")):
                summary = http.get("/api/billing/summary")
                listing = http.get("/api/admin/billing/households")
                saved = http.patch("/api/admin/billing/households/home-01", json={"monthly_image_limit": 50})
        for answer in (summary, listing):
            self.assertEqual(answer.status_code, 503)
            self.assertEqual(answer.json()["detail"], "利用状況を読み込めませんでした。少し待ってからもう一度お試しください。")
        self.assertEqual(saved.status_code, 200)
        self.assertEqual(saved.json()["image_limit"], {"default": 300, "household": 50})
        self.assertEqual(self.store.documents[("households", "home-01")]["monthly_image_limit"], 50)


# ===== 大きな写真でもメモリを使いすぎない =====
def _jpeg(width, height):
    output = BytesIO()
    Image.new("RGB", (width, height), (200, 180, 160)).save(output, format="JPEG", quality=60)
    return output.getvalue()


class LargePhotoTests(unittest.TestCase):
    def test_large_jpeg_is_decoded_at_reduced_size(self):
        data = _jpeg(8000, 6000)
        with Image.open(BytesIO(data)) as source:
            image_storage._decode_reduced(source, 1800)
            # 1/4 に縮めて読む（残す大きさ 1800px を下回らない範囲で最小）。
            self.assertEqual(source.size, (2000, 1500))

    def test_small_jpeg_is_not_reduced(self):
        with Image.open(BytesIO(_jpeg(1600, 1200))) as source:
            image_storage._decode_reduced(source, 1800)
            self.assertEqual(source.size, (1600, 1200))

    def test_compressed_result_keeps_the_configured_size(self):
        encoded, content_type = image_storage.compress_receipt_image(_jpeg(8000, 6000))
        self.assertEqual(content_type, "image/jpeg")
        with Image.open(BytesIO(encoded)) as result:
            self.assertEqual(max(result.size), settings.RECEIPT_IMAGE_MAX_DIMENSION)

    def test_png_stuffed_with_text_is_refused(self):
        # 写真に要らない文字情報を大量に詰めたPNGは、小さなファイルでも展開にメモリを使うので断る。
        from PIL import PngImagePlugin

        info = PngImagePlugin.PngInfo()
        for index in range(3):
            info.add_text(f"note{index}", "a" * 600_000, zip=True)
        stuffed = BytesIO()
        Image.new("RGB", (32, 32), "white").save(stuffed, format="PNG", pnginfo=info)
        self.assertLess(len(stuffed.getvalue()), 100_000)
        with self.assertRaises(image_storage.ImageInputError):
            image_storage.compress_receipt_image(stuffed.getvalue())

        # 文字情報が少しだけなら、ふつうに受け付ける。
        info = PngImagePlugin.PngInfo()
        info.add_text("Software", "camera")
        plain = BytesIO()
        Image.new("RGB", (32, 32), "white").save(plain, format="PNG", pnginfo=info)
        self.assertTrue(image_storage.compress_receipt_image(plain.getvalue())[0])

    def test_huge_non_jpeg_is_rejected_before_decoding(self):
        output = BytesIO()
        Image.new("L", (6000, 4000), 255).save(output, format="PNG")
        with self.assertRaises(image_storage.ImageInputError):
            image_storage.compress_receipt_image(output.getvalue())

    def test_limits_follow_the_memory_each_format_needs(self):
        # プログレッシブ形式のJPEGは、縮小して読んでも元の大きさ分の作業領域が要る。PNGなどは丸ごと展開する。
        self.assertLess(image_storage.MAX_PIXELS_PROGRESSIVE_JPEG, image_storage.MAX_PIXELS_JPEG)
        self.assertLessEqual(image_storage.MAX_PIXELS_OTHER, 10_000_000)

        progressive = BytesIO()
        Image.new("RGB", (1200, 900), (200, 180, 160)).save(progressive, format="JPEG", quality=60, progressive=True)
        with patch.object(image_storage, "MAX_PIXELS_PROGRESSIVE_JPEG", 1_000_000):
            with self.assertRaises(image_storage.ImageInputError):
                image_storage.compress_receipt_image(progressive.getvalue())
            # 同じ大きさでも、ふつうのJPEGは受け付ける。
            encoded, _ = image_storage.compress_receipt_image(_jpeg(1200, 900))
        self.assertTrue(encoded)
        # 上限の中なら、プログレッシブ形式も読める。
        self.assertTrue(image_storage.compress_receipt_image(progressive.getvalue())[0])

    def test_jpeg_saved_in_several_passes_gets_the_lower_limit(self):
        # 色の成分を1つずつ別々に保存したJPEG（プログレッシブ形式ではない）も、縮小して読むときに
        # 元の大きさ分の作業領域が要る。プログレッシブ形式と同じ、低いほうの上限で確かめる。
        def crafted(components_in_first_scan):
            frame = bytes([0xFF, 0xC0, 0x00, 0x11, 0x08, 0x03, 0x84, 0x04, 0xB0, 0x03,
                           0x01, 0x11, 0x00, 0x02, 0x11, 0x00, 0x03, 0x11, 0x00])
            selectors = b"".join(bytes([index + 1, 0x00]) for index in range(components_in_first_scan))
            scan = bytes([0xFF, 0xDA, 0x00, 6 + 2 * components_in_first_scan, components_in_first_scan]) + selectors + bytes([0x00, 0x3F, 0x00])
            return bytes([0xFF, 0xD8]) + frame + scan

        separate, together = crafted(1), crafted(3)
        self.assertTrue(image_storage._jpeg_has_several_scans(separate))
        self.assertFalse(image_storage._jpeg_has_several_scans(together))
        self.assertFalse(image_storage._jpeg_has_several_scans(_jpeg(64, 48)))
        progressive = BytesIO()
        Image.new("RGB", (64, 48), (200, 180, 160)).save(progressive, format="JPEG", progressive=True)
        self.assertTrue(image_storage._jpeg_has_several_scans(progressive.getvalue()))
        # 並びを読み取れないものは、低いほうの上限で扱う。
        for broken in (b"", b"not a jpeg", bytes([0xFF, 0xD8]), bytes([0xFF, 0xD8, 0xFF, 0xD9]), together[:10]):
            self.assertTrue(image_storage._jpeg_has_several_scans(broken))

        # 1200x900（108万画素）。上限を100万画素にすると、分けて保存したものだけが「大きすぎる」と断られる。
        with patch.object(image_storage, "MAX_PIXELS_PROGRESSIVE_JPEG", 1_000_000):
            with self.assertRaises(image_storage.ImageInputError) as refused:
                image_storage.compress_receipt_image(separate)
            self.assertIn("解像度", str(refused.exception))
            with self.assertRaises(image_storage.ImageInputError) as unreadable:
                image_storage.compress_receipt_image(together)
            # まとめて保存したものは、画素数の確認は通る（中身のないテスト用のファイルなので、読み込みで失敗する）。
            self.assertNotIn("解像度", str(unreadable.exception))

    def test_jpeg_that_hides_its_real_layout_gets_the_lower_limit(self):
        # 「FF 00」は区切りの印ではない。画像を開く側はこれを読み飛ばして、すぐ後ろの本物の並びを読む。
        # ここを「長さつきの区切り」として飛び越えると、本物の並び（色の成分を1つずつ別々に保存）を見落とし、
        # コメントの中に置いた見せかけの並び（まとめて保存）を信じて、高いほうの上限で受け付けてしまう。
        plain = _jpeg(16, 16)
        tables, position = b"", 2
        while plain[position + 1] != 0xDA:
            length = int.from_bytes(plain[position + 2:position + 4], "big")
            if plain[position + 1] in (0xDB, 0xC4):
                # 色を戻すための表だけを、ふつうのJPEGから借りる。
                tables += plain[position:position + 2 + length]
            position += 2 + length
        frame = bytes([0xFF, 0xC0, 0x00, 0x11, 0x08, 0x03, 0x84, 0x04, 0xB0, 0x03,
                       0x01, 0x11, 0x00, 0x02, 0x11, 0x00, 0x03, 0x11, 0x00])

        def scan(*components):
            selectors = b"".join(bytes([component, 0x00]) for component in components)
            return bytes([0xFF, 0xDA, 0x00, 6 + 2 * len(components), len(components)]) + selectors + bytes([0x00, 0x3F, 0x00])

        real = tables + frame + b"".join(scan(component) + bytes(2) for component in (1, 2, 3))
        decoy = frame + scan(1, 2, 3)
        comment = bytes([0xFF, 0xFE]) + (2 + len(decoy)).to_bytes(2, "big")
        # 「FF 00」の後ろの2バイトを長さとして読むと、ちょうど見せかけの並びの先頭に着くようにする。
        jump = (len(real) + len(comment) + 2).to_bytes(2, "big")
        self.assertNotIn(0xFF, jump)
        rest = jump + real + comment + decoy + bytes([0xFF, 0xD9])
        hidden = bytes([0xFF, 0xD8, 0xFF, 0x00]) + rest

        self.assertTrue(image_storage._jpeg_has_several_scans(hidden))
        # JPEGの印として使われない値は、どれも「読み取れない」として扱う。
        for value in (0x02, 0x4F, 0xBF):
            self.assertTrue(image_storage._jpeg_has_several_scans(bytes([0xFF, 0xD8, 0xFF, value]) + rest))
        # 実際に開ける写真なので、上限の中なら受け付ける。
        self.assertTrue(image_storage.compress_receipt_image(hidden)[0])
        # 1200x900（108万画素）。低いほうの上限を100万画素にすると、「大きすぎる」と断られる。
        with patch.object(image_storage, "MAX_PIXELS_PROGRESSIVE_JPEG", 1_000_000):
            with self.assertRaises(image_storage.ImageInputError) as refused:
                image_storage.compress_receipt_image(hidden)
            self.assertIn("解像度", str(refused.exception))

    def test_webp_gets_its_own_lower_limit(self):
        # WebP は、同じ画素数のPNGの約2倍のメモリを使うので、上限を別に持つ。
        self.assertLessEqual(image_storage.MAX_PIXELS_WEBP, 5_000_000)
        self.assertLess(image_storage.MAX_PIXELS_WEBP, image_storage.MAX_PIXELS_OTHER)
        picture = Image.new("RGB", (1200, 900), (200, 180, 160))
        webp, png = BytesIO(), BytesIO()
        picture.save(webp, format="WEBP")
        picture.save(png, format="PNG")
        with patch.object(image_storage, "MAX_PIXELS_WEBP", 1_000_000):
            with self.assertRaises(image_storage.ImageInputError) as refused:
                image_storage.compress_receipt_image(webp.getvalue())
            self.assertIn("解像度", str(refused.exception))
            # 同じ大きさのPNGは、PNGの上限で確かめるので受け付ける。
            self.assertTrue(image_storage.compress_receipt_image(png.getvalue())[0])
        # 上限の中なら、WebP も読める。
        self.assertTrue(image_storage.compress_receipt_image(webp.getvalue())[0])

    def test_only_photo_formats_are_opened(self):
        # アイコンの形式は「開いた時点で中身を展開する」ので、画素数を確かめる前にメモリを使ってしまう。
        # 写真として受け付ける形式（JPEG・PNG・WebP）以外は、開かずに断る。
        picture = Image.new("RGB", (64, 64), (200, 180, 160))
        refused = []
        for image_format in ("ICO", "BMP", "GIF", "TIFF"):
            output = BytesIO()
            picture.save(output, format=image_format)
            refused.append(output.getvalue())
        refused.append(bytes([0x00, 0x00, 0x00, 0x0C]) + b"jP  " + bytes([0x0D, 0x0A, 0x87, 0x0A]) + bytes(64))
        for data in refused:
            with self.assertRaises(image_storage.ImageInputError) as caught:
                image_storage.compress_receipt_image(data)
            self.assertIn("JPEGまたはPNG", str(caught.exception))
            # 一覧用の小さな画像も作らない（開けなかったときは、元のデータをそのまま返す作り）。
            self.assertEqual(image_storage.create_receipt_thumbnail(data)[0], data)

        accepted = []
        for image_format in ("JPEG", "PNG", "WEBP"):
            output = BytesIO()
            picture.save(output, format=image_format)
            accepted.append(output.getvalue())
        # 一部のカメラが保存する「2枚組のJPEG」（MPO）も、これまでどおり受け付ける。
        output = BytesIO()
        picture.save(output, format="MPO", save_all=True, append_images=[picture.copy()])
        with Image.open(BytesIO(output.getvalue())) as opened:
            self.assertEqual(opened.format, "MPO")
        accepted.append(output.getvalue())
        for data in accepted:
            encoded, content_type = image_storage.compress_receipt_image(data)
            self.assertTrue(encoded)
            self.assertEqual(content_type, "image/jpeg")
            self.assertNotEqual(image_storage.create_receipt_thumbnail(data)[0], data)

    def test_transparent_picture_is_placed_on_white(self):
        for mode, clear, solid in (("RGBA", (0, 0, 0, 0), (255, 0, 0, 255)), ("LA", (0, 0), (0, 255))):
            with self.subTest(mode=mode):
                picture = Image.new(mode, (300, 300), clear)
                picture.paste(solid, (0, 0, 150, 300))
                output = BytesIO()
                picture.save(output, format="PNG")

                encoded, _ = image_storage.compress_receipt_image(output.getvalue())

                with Image.open(BytesIO(encoded)) as result:
                    left = result.convert("RGB").getpixel((40, 150))
                    right = result.convert("RGB").getpixel((260, 150))
                # 透明だった右半分は白になる（黒く塗りつぶされない）。
                self.assertGreater(min(right), 230)
                # 不透明だった左半分は元の色のまま。
                if mode == "RGBA":
                    self.assertGreater(left[0], 200)
                    self.assertLess(left[1], 80)
                else:
                    self.assertLess(max(left), 40)

    def test_transparent_picture_is_not_copied_before_placing_on_white(self):
        # 白い背景へ貼る前に別の形式へ作り直すと、元の大きさの写しが1つ余計に要る
        # （1,000万画素の白黒＋透過のPNGで、約77MBで済むところが約115MBになる）。
        for mode, clear, solid in (("RGBA", (0, 0, 0, 0), (255, 0, 0, 255)), ("LA", (0, 0), (0, 255))):
            with self.subTest(mode=mode):
                picture = Image.new(mode, (300, 300), clear)
                picture.paste(solid, (0, 0, 150, 300))
                picture.paste(solid[:-1] + (128,), (0, 0, 150, 20))
                # これまでの方法（色つきの透過画像へ作り直してから貼る）の結果。
                expected = Image.new("RGB", picture.size, "white")
                reference = picture.convert("RGBA")
                expected.paste(reference, mask=reference)

                converted_to = []
                original_convert = Image.Image.convert

                def recording_convert(image, *args, **kwargs):
                    converted_to.append(args[0] if args else kwargs.get("mode"))
                    return original_convert(image, *args, **kwargs)

                with patch.object(Image.Image, "convert", recording_convert):
                    flattened = image_storage._flatten_to_rgb(picture)

                self.assertEqual(converted_to, [])
                self.assertEqual(flattened.mode, "RGB")
                # 見た目は、作り直してから貼ったときと1画素も変わらない（半透明の部分も含めて）。
                self.assertEqual(flattened.tobytes(), expected.tobytes())

    def test_sideways_photo_is_still_turned_upright(self):
        # スマートフォンの写真は「横倒しの画像＋向きの情報」で保存されていることが多い。
        exif = Image.Exif()
        exif[0x0112] = 6
        picture = Image.new("RGB", (400, 200), (255, 255, 255))
        picture.paste((0, 0, 0), (0, 0, 100, 200))
        output = BytesIO()
        picture.save(output, format="JPEG", quality=90, exif=exif.tobytes())

        encoded, _ = image_storage.compress_receipt_image(output.getvalue())

        with Image.open(BytesIO(encoded)) as result:
            self.assertEqual(result.size, (200, 400))
            # 左端にあった黒い帯は、起こした後は上端に来る。
            self.assertLess(max(result.convert("RGB").getpixel((100, 40))), 60)
            self.assertGreater(min(result.convert("RGB").getpixel((100, 300))), 200)
            # 向きの情報は残さない（残すと、表示する側でもう一度回されてしまう）。
            self.assertEqual(result.getexif().get(0x0112, 1), 1)

    def test_thumbnail_is_still_produced(self):
        thumb, content_type = image_storage.create_receipt_thumbnail(_jpeg(1800, 1350))
        self.assertEqual(content_type, "image/jpeg")
        with Image.open(BytesIO(thumb)) as result:
            self.assertEqual(max(result.size), 480)


if __name__ == "__main__":
    unittest.main()
