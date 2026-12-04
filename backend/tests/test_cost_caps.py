"""人数が増えても費用に天井があることを確かめるテスト。

- 1つの家計簿が1か月にAIで読み取れる枚数には上限があり、使わなかった分は戻る。
- 「全件の読み込み」は、同じ人が短い時間に繰り返せる回数に上限がある。
- 送られた画像は、ログインと権限を確かめてから受け取る。大きすぎる送信は途中で止める。
- AIへの依頼は返答の長さに上限をつけ、一時的な失敗は1回だけやり直す。
"""

import asyncio
import json
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
from fastapi.testclient import TestClient
from google.cloud import firestore

from app.auth import AuthenticatedUser, require_authorized_user
from app.config import settings
from app.main import app
from app.services import ai_service, billing_service, image_storage, tenant_service
from app.services.ai_service import ReceiptAnalysisError, analyze_receipt_image
from app.services.billing_service import (
    AnalysisQuotaExceeded,
    BillingStorageError,
    analysis_quota_status,
    assert_analysis_allowed,
    release_analysis_images,
    reserve_analysis_images,
)
from app.services.image_storage import ImageInputError
from app.services.rate_limit import SlidingWindowLimiter

HOUSEHOLD = "home-test"
PERIOD = "2026-12"


def _member(**overrides):
    values = {
        "subject": "user-1",
        "email": "user@example.com",
        "household_id": HOUSEHOLD,
        "household_name": "テスト家",
        "household_role": "owner",
    }
    values.update(overrides)
    return AuthenticatedUser(**values)


def _image(name, content=None):
    return ("files", (name, content if content is not None else f"raw-{name}".encode(), "image/jpeg"))


# ===== 回数制限の部品 =====
class SlidingWindowLimiterTests(unittest.TestCase):
    def test_allows_the_limit_then_reports_how_long_to_wait(self):
        limiter = SlidingWindowLimiter(3, 600)
        self.assertEqual([limiter.check("a", now=t) for t in (0, 10, 20)], [0, 0, 0])
        # 4回目は断る。いちばん古い1回（0秒）が窓の外へ出るまでの秒数を返す。
        self.assertEqual(limiter.check("a", now=30), 570)
        self.assertEqual(limiter.check("a", now=599), 1)

    def test_allows_again_after_the_window_has_passed(self):
        limiter = SlidingWindowLimiter(2, 600)
        limiter.check("a", now=0)
        limiter.check("a", now=100)
        self.assertGreater(limiter.check("a", now=200), 0)
        self.assertEqual(limiter.check("a", now=601), 0)
        # 断られた分は回数に数えない（断られ続けても、いつまでも再開できなくなることはない）。
        self.assertGreater(limiter.check("a", now=650), 0)
        self.assertEqual(limiter.check("a", now=701), 0)

    def test_asking_how_long_to_wait_does_not_use_up_the_allowance(self):
        limiter = SlidingWindowLimiter(2, 600)
        self.assertEqual(limiter.retry_after("a", now=0), 0)
        limiter.check("a", now=0)
        # 何度尋ねても、回数は減らない。
        self.assertEqual([limiter.retry_after("a", now=1) for _ in range(5)], [0] * 5)
        limiter.check("a", now=10)
        self.assertEqual(limiter.retry_after("a", now=20), 580)
        self.assertEqual(limiter.retry_after("b", now=20), 0)
        # いちばん古い1回が窓の外へ出れば、また使える。
        self.assertEqual(limiter.retry_after("a", now=601), 0)
        self.assertEqual(SlidingWindowLimiter(0, 600).retry_after("a", now=0), 0)

    def test_work_whose_size_is_known_afterwards_is_reserved_first(self):
        limiter = SlidingWindowLimiter(2, 600)
        wait, first = limiter.reserve("a", now=0)
        self.assertEqual(wait, 0)
        wait, second = limiter.reserve("a", now=1)
        self.assertEqual(wait, 0)
        # 2件が進行中の間は、3件目を始められない（同時に届いた依頼が上限をすり抜けない）。
        self.assertEqual(limiter.reserve("a", now=2), (598, None))
        # 終わってみたら軽かった分は、実際の重さに直す。直した分だけ、また使える。
        limiter.settle("a", first, 0.25)
        limiter.settle("a", second, 0.25)
        self.assertEqual(limiter.retry_after("a", now=3), 0)
        # 残りが1回分に満たなくても、残っていれば始められる（終わってから、実際の重さに直す）。
        self.assertEqual([limiter.reserve("a", weight=0.5, now=t)[0] for t in (4, 5, 6)], [0, 0, 0])
        self.assertEqual(limiter.reserve("a", now=7)[0], 593)

    def test_settling_to_nothing_forgets_the_work(self):
        limiter = SlidingWindowLimiter(1, 600)
        for moment in range(50):
            wait, entry = limiter.reserve("a", now=moment)
            self.assertEqual(wait, 0)
            limiter.settle("a", entry, 0)
        self.assertEqual(len(limiter._events["a"]), 0)
        # 確保した分より重くはしない。
        wait, entry = limiter.reserve("a", weight=0.5, now=60)
        limiter.settle("a", entry, 3)
        self.assertEqual(entry[1], 0.5)
        # 忘れられた相手の分や、制限を使っていないときの分を直しても、何も起きない。
        limiter.reset()
        limiter.settle("a", entry, 0)
        limiter.settle("a", None, 1)
        self.assertEqual(SlidingWindowLimiter(0, 600).reserve("a", now=0), (0, None))

    def test_wait_is_until_enough_old_work_has_left_the_window(self):
        limiter = SlidingWindowLimiter(1, 600)
        for moment in (0, 100, 200, 300):
            limiter.settle("a", limiter.reserve("a", now=moment)[1], 0.25)
        # 合計がちょうど上限。いちばん古い分（0秒）が窓の外へ出れば、また使える。
        self.assertEqual(limiter.retry_after("a", now=310), 290)
        self.assertEqual(limiter.check("a", now=310), 290)
        self.assertEqual(limiter.check("a", now=601), 0)

    def test_each_person_is_counted_separately(self):
        limiter = SlidingWindowLimiter(1, 600)
        self.assertEqual(limiter.check("a", now=0), 0)
        self.assertEqual(limiter.check("b", now=0), 0)
        self.assertGreater(limiter.check("a", now=1), 0)

    def test_zero_turns_the_limit_off(self):
        limiter = SlidingWindowLimiter(0, 600)
        self.assertFalse(limiter.enabled)
        self.assertEqual([limiter.check("a", now=t) for t in range(50)], [0] * 50)

    def test_memory_use_is_bounded(self):
        limiter = SlidingWindowLimiter(1, 600, max_keys=3)
        for index in range(10):
            limiter.check(f"user-{index}", now=index)
        self.assertEqual(len(limiter._events), 3)
        # 最近の相手は覚えている。
        self.assertGreater(limiter.check("user-9", now=11), 0)


class FullSyncLimitTests(unittest.TestCase):
    def setUp(self):
        self.client = TestClient(app)
        app.dependency_overrides[require_authorized_user] = lambda: _member()

    def tearDown(self):
        app.dependency_overrides.clear()

    @patch("app.api.endpoints._record_activity_safely", new_callable=AsyncMock)
    @patch("app.api.endpoints.list_receipts", return_value=[{"id": "r1"}])
    def test_repeated_full_reads_are_stopped(self, list_receipts, record):
        with (
            patch("app.api.endpoints._full_sync_limit_applies", return_value=True),
            patch("app.api.endpoints.full_sync_limiter", SlidingWindowLimiter(2, 600)),
        ):
            statuses = [self.client.get("/api/receipts").status_code for _ in range(2)]
            refused = self.client.get("/api/receipts")

        self.assertEqual(statuses, [200, 200])
        self.assertEqual(refused.status_code, 429)
        self.assertGreater(int(refused.headers["retry-after"]), 0)
        # どのくらい待てばよいかを伝える。
        self.assertEqual(
            refused.json()["detail"],
            "記録の読み込みが続いたため、少し時間をおいています。約10分後にもう一度お試しください。",
        )
        # 断ったときは、記録を1件も読みに行かない。
        self.assertEqual(list_receipts.call_count, 2)

    @patch("app.api.endpoints._record_activity_safely", new_callable=AsyncMock)
    @patch("app.api.endpoints.list_receipt_changes", return_value={"receipts": [], "deleted_ids": []})
    def test_everyday_sync_is_never_limited(self, list_changes, record):
        from datetime import datetime, timedelta, timezone

        since = (datetime.now(timezone.utc) - timedelta(minutes=30)).isoformat()
        with (
            patch("app.api.endpoints._full_sync_limit_applies", return_value=True),
            patch("app.api.endpoints.full_sync_limiter", SlidingWindowLimiter(1, 600)),
        ):
            statuses = [
                self.client.get("/api/receipts", headers={"X-Sync-Since": since}).status_code
                for _ in range(8)
            ]
        self.assertEqual(statuses, [200] * 8)

    @patch("app.api.endpoints._record_activity_safely", new_callable=AsyncMock)
    @patch("app.api.endpoints.list_receipt_changes")
    def test_large_answers_to_everyday_sync_are_counted(self, list_changes, record):
        # 一括変更の直後などは、新しい起点でも大量の記録が返る。
        # 同じ起点を送り続けて、大量の記録を何度でも読み直す抜け道がないこと。
        from datetime import datetime, timedelta, timezone

        list_changes.return_value = {"receipts": [{"id": f"r{index}"} for index in range(250)], "deleted_ids": []}
        since = (datetime.now(timezone.utc) - timedelta(minutes=30)).isoformat()
        with (
            patch("app.api.endpoints._full_sync_limit_applies", return_value=True),
            patch("app.api.endpoints.full_sync_limiter", SlidingWindowLimiter(2, 600)),
        ):
            responses = [self.client.get("/api/receipts", headers={"X-Sync-Since": since}) for _ in range(4)]

        self.assertEqual([response.status_code for response in responses], [200, 200, 429, 429])
        self.assertGreater(int(responses[2].headers["retry-after"]), 0)
        # 断ったときは、記録を読みに行かない。
        self.assertEqual(list_changes.call_count, 2)

    @patch("app.api.endpoints._record_activity_safely", new_callable=AsyncMock)
    @patch("app.api.endpoints.list_receipt_changes")
    def test_deleted_records_count_toward_a_large_answer(self, list_changes, record):
        from datetime import datetime, timedelta, timezone

        list_changes.return_value = {
            "receipts": [{"id": f"r{index}"} for index in range(120)],
            "deleted_ids": [f"d{index}" for index in range(120)],
        }
        since = (datetime.now(timezone.utc) - timedelta(minutes=30)).isoformat()
        with (
            patch("app.api.endpoints._full_sync_limit_applies", return_value=True),
            patch("app.api.endpoints.full_sync_limiter", SlidingWindowLimiter(1, 600)),
        ):
            statuses = [
                self.client.get("/api/receipts", headers={"X-Sync-Since": since}).status_code
                for _ in range(2)
            ]
        self.assertEqual(statuses, [200, 429])

    @patch("app.api.endpoints._record_activity_safely", new_callable=AsyncMock)
    @patch("app.api.endpoints.list_receipt_changes")
    def test_answers_are_counted_by_the_number_of_records(self, list_changes, record):
        # 1回の返事が小さくても、返した記録の合計で数える（200件で、重い読み込み1回分）。
        # 「1回の返事を200件以下にすれば、何度でも読み直せる」という抜け道がないこと。
        from datetime import datetime, timedelta, timezone

        list_changes.return_value = {"receipts": [{"id": f"r{index}"} for index in range(50)], "deleted_ids": []}
        since = (datetime.now(timezone.utc) - timedelta(minutes=30)).isoformat()
        with (
            patch("app.api.endpoints._full_sync_limit_applies", return_value=True),
            patch("app.api.endpoints.full_sync_limiter", SlidingWindowLimiter(1, 600)),
        ):
            responses = [self.client.get("/api/receipts", headers={"X-Sync-Since": since}) for _ in range(6)]
        self.assertEqual([response.status_code for response in responses], [200, 200, 200, 200, 429, 429])
        self.assertGreater(int(responses[4].headers["retry-after"]), 0)
        self.assertEqual(list_changes.call_count, 4)

    @patch("app.api.endpoints._record_activity_safely", new_callable=AsyncMock)
    @patch("app.api.endpoints.list_receipt_changes")
    def test_an_answer_of_two_hundred_records_is_one_heavy_read(self, list_changes, record):
        from datetime import datetime, timedelta, timezone

        list_changes.return_value = {"receipts": [{"id": f"r{index}"} for index in range(200)], "deleted_ids": []}
        since = (datetime.now(timezone.utc) - timedelta(minutes=30)).isoformat()
        with (
            patch("app.api.endpoints._full_sync_limit_applies", return_value=True),
            patch("app.api.endpoints.full_sync_limiter", SlidingWindowLimiter(1, 600)),
        ):
            statuses = [
                self.client.get("/api/receipts", headers={"X-Sync-Since": since}).status_code
                for _ in range(3)
            ]
        self.assertEqual(statuses, [200, 429, 429])
        self.assertEqual(list_changes.call_count, 1)

    @patch("app.api.endpoints._record_activity_safely", new_callable=AsyncMock)
    @patch("app.api.endpoints.list_receipt_changes")
    def test_the_allowance_is_held_while_the_read_is_running(self, list_changes, record):
        # 読む前に1回分を確保するので、同時に届いた依頼が上限をすり抜けない。
        from datetime import datetime, timedelta, timezone

        from app.api import endpoints

        seen = []

        def reading(household_id, since_at):
            # 読み込みの最中に、同じ人の次の依頼が届いたら待たされること。
            seen.append(endpoints.full_sync_limiter.retry_after(f"{HOUSEHOLD}:user-1"))
            return {"receipts": [], "deleted_ids": []}

        list_changes.side_effect = reading
        since = (datetime.now(timezone.utc) - timedelta(minutes=30)).isoformat()
        with (
            patch("app.api.endpoints._full_sync_limit_applies", return_value=True),
            patch("app.api.endpoints.full_sync_limiter", SlidingWindowLimiter(1, 600)),
        ):
            statuses = [
                self.client.get("/api/receipts", headers={"X-Sync-Since": since}).status_code
                for _ in range(3)
            ]
            after = endpoints.full_sync_limiter.retry_after(f"{HOUSEHOLD}:user-1")
        self.assertEqual(statuses, [200, 200, 200])
        self.assertTrue(all(wait > 0 for wait in seen), seen)
        # 変わった記録がなければ、読み終えたあとは回数を使っていない。
        self.assertEqual(after, 0)

    @patch("app.api.endpoints._record_activity_safely", new_callable=AsyncMock)
    @patch("app.api.endpoints.list_receipt_changes")
    def test_a_read_that_fails_does_not_use_the_allowance(self, list_changes, record):
        from datetime import datetime, timedelta, timezone

        from app.services.shared_storage import SharedStorageError

        list_changes.side_effect = [SharedStorageError("読み込めませんでした。"), {"receipts": [], "deleted_ids": []}]
        since = (datetime.now(timezone.utc) - timedelta(minutes=30)).isoformat()
        with (
            patch("app.api.endpoints._full_sync_limit_applies", return_value=True),
            patch("app.api.endpoints.full_sync_limiter", SlidingWindowLimiter(1, 600)),
        ):
            statuses = [
                self.client.get("/api/receipts", headers={"X-Sync-Since": since}).status_code
                for _ in range(2)
            ]
        self.assertEqual(statuses, [503, 200])

    @patch("app.api.endpoints._record_activity_safely", new_callable=AsyncMock)
    @patch("app.api.endpoints.list_receipt_changes", return_value={"receipts": [], "deleted_ids": []})
    @patch("app.api.endpoints.list_receipts", return_value=[{"id": "r1"}])
    def test_everyday_sync_also_waits_once_the_allowance_is_used_up(self, list_receipts, list_changes, record):
        # 全件の読み込みを使い切った人は、ふつうの同期も少し待つ（読み込みを続けさせない）。
        from datetime import datetime, timedelta, timezone

        since = (datetime.now(timezone.utc) - timedelta(minutes=30)).isoformat()
        with (
            patch("app.api.endpoints._full_sync_limit_applies", return_value=True),
            patch("app.api.endpoints.full_sync_limiter", SlidingWindowLimiter(1, 600)),
        ):
            full = self.client.get("/api/receipts")
            delta = self.client.get("/api/receipts", headers={"X-Sync-Since": since})

        self.assertEqual((full.status_code, delta.status_code), (200, 429))
        self.assertIn("分後にもう一度お試しください。", delta.json()["detail"])
        list_changes.assert_not_called()

    @patch("app.api.endpoints._record_activity_safely", new_callable=AsyncMock)
    @patch("app.api.endpoints.list_receipt_changes", return_value={"receipts": [], "deleted_ids": []})
    def test_asking_for_a_long_history_counts_as_a_full_read(self, list_changes, record):
        # 古い起点を送り続ければ回数制限なしで大量に読める、という抜け道がないこと。
        from datetime import datetime, timedelta, timezone

        old = (datetime.now(timezone.utc) - timedelta(days=200)).isoformat()
        with (
            patch("app.api.endpoints._full_sync_limit_applies", return_value=True),
            patch("app.api.endpoints.full_sync_limiter", SlidingWindowLimiter(2, 600)),
        ):
            statuses = [
                self.client.get("/api/receipts", headers={"X-Sync-Since": old}).status_code
                for _ in range(3)
            ]
        self.assertEqual(statuses, [200, 200, 429])
        self.assertEqual(list_changes.call_count, 2)

    @patch("app.api.endpoints._record_activity_safely", new_callable=AsyncMock)
    @patch("app.api.endpoints.list_receipts", return_value=[])
    def test_people_are_limited_separately(self, list_receipts, record):
        with (
            patch("app.api.endpoints._full_sync_limit_applies", return_value=True),
            patch("app.api.endpoints.full_sync_limiter", SlidingWindowLimiter(1, 600)),
        ):
            first = self.client.get("/api/receipts").status_code
            app.dependency_overrides[require_authorized_user] = lambda: _member(subject="user-2")
            second = self.client.get("/api/receipts").status_code
            again = self.client.get("/api/receipts").status_code
        self.assertEqual([first, second, again], [200, 200, 429])

    def test_limit_is_off_without_login(self):
        # ログインを使わない手元での確認では、全員が同じ利用者になるので制限しない。
        from app.api import endpoints

        with patch.object(settings, "AUTH_REQUIRED", False):
            self.assertFalse(endpoints._full_sync_limit_applies())
        with patch.object(settings, "AUTH_REQUIRED", True):
            self.assertEqual(endpoints._full_sync_limit_applies(), endpoints.full_sync_limiter.enabled)


# ===== 1か月に読み取れる枚数 =====
class _Snapshot:
    def __init__(self, data):
        self._data = data
        self.exists = data is not None

    def to_dict(self):
        return dict(self._data) if self._data is not None else None


class _Document:
    def __init__(self, store, path):
        self.store = store
        self.path = path

    def collection(self, name):
        return _Collection(self.store, self.path + (name,))

    def get(self, transaction=None):
        self.store.reads.append((self.path, transaction is not None))
        return _Snapshot(self.store.documents.get(self.path))

    def set(self, data, merge=False):
        self.store.apply(self.path, data, merge)


class _Collection:
    def __init__(self, store, path):
        self.store = store
        self.path = path

    def document(self, document_id):
        return _Document(self.store, self.path + (document_id,))


class _Transaction:
    def __init__(self):
        self.writes = []

    def set(self, reference, data, merge=False):
        self.writes.append((reference.path, data, merge))


class _QuotaStore:
    """Firestore の代わり。トランザクションは「成功したら書く、失敗したら何も書かない」だけを再現する。"""

    def __init__(self):
        self.documents = {}
        self.reads = []
        self.transactions = 0

    def collection(self, name):
        return _Collection(self, (name,))

    def apply(self, path, data, merge):
        current = dict(self.documents.get(path) or {}) if merge else {}
        for key, value in data.items():
            if value is firestore.SERVER_TIMESTAMP:
                current[key] = "now"
            elif isinstance(value, firestore.Increment):
                current[key] = (current.get(key) or 0) + value.value
            else:
                current[key] = value
        self.documents[path] = current

    def run(self, client, work):
        self.transactions += 1
        transaction = _Transaction()
        result = work(transaction)
        for path, data, merge in transaction.writes:
            self.apply(path, data, merge)
        return result

    def used(self, household=HOUSEHOLD, period=PERIOD):
        return (self.documents.get(("households", household, "usage_periods", period)) or {}).get("quota_images", 0)


class BulkEditLimitTests(unittest.TestCase):
    """品名の一括変更とカテゴリの付け替えは、全件を読んで書き換える。繰り返せる回数に上限がある。"""

    def setUp(self):
        self.client = TestClient(app)
        app.dependency_overrides[require_authorized_user] = lambda: _member(household_role="member")

    def tearDown(self):
        app.dependency_overrides.clear()

    def _rename(self):
        return self.client.patch("/api/items/master", json={"old_name": "ない品", "new_name": "別の品", "category": "食費"})

    def _reassign(self):
        return self.client.post("/api/household/categories/reassign", json={"from_name": "日用品", "to_name": "生活用品"})

    @patch("app.api.endpoints._record_activity_safely", new_callable=AsyncMock)
    @patch("app.api.endpoints.update_item_master", return_value={"affected_receipts": 0, "scanned_receipts": 500})
    def test_repeated_bulk_renames_are_stopped(self, rename, record):
        with (
            patch.object(settings, "AUTH_REQUIRED", True),
            patch("app.api.endpoints.bulk_edit_limiter", SlidingWindowLimiter(2, 600)),
        ):
            responses = [self._rename() for _ in range(4)]

        self.assertEqual([response.status_code for response in responses], [200, 200, 429, 429])
        self.assertGreater(int(responses[2].headers["retry-after"]), 0)
        self.assertIn("まとめての変更", responses[2].json()["detail"])
        # どのくらい待てばよいかを添える。
        self.assertIn("約10分後", responses[2].json()["detail"])
        # 断ったときは、記録を1件も読みに行かない。
        self.assertEqual(rename.call_count, 2)

    @patch("app.api.endpoints._record_activity_safely", new_callable=AsyncMock)
    @patch("app.api.endpoints.update_item_master", return_value={"affected_receipts": 0, "scanned_receipts": 500})
    def test_rename_that_matches_nothing_is_still_recorded_as_a_full_read(self, rename, record):
        response = self._rename()

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["affected_receipts"], 0)
        # 該当がなくても500件を読んでいる。利用量には、実際に読んだ件数を残す。
        self.assertEqual(record.await_args.kwargs["firestore_reads"], 500)
        self.assertEqual(record.await_args.kwargs["firestore_writes"], 0)

    @patch("app.api.endpoints._record_activity_safely", new_callable=AsyncMock)
    @patch("app.api.endpoints.reassign_category")
    def test_repeated_category_changes_are_stopped(self, reassign, record):
        reassign.return_value = {"settings": {"categories": []}, "affected_receipts": 3, "scanned_receipts": 500}
        with (
            patch.object(settings, "AUTH_REQUIRED", True),
            patch("app.api.endpoints.bulk_edit_limiter", SlidingWindowLimiter(1, 600)),
        ):
            first = self._reassign()
            second = self._reassign()

        self.assertEqual((first.status_code, second.status_code), (200, 429))
        self.assertEqual(first.json()["affected_receipts"], 3)
        # 読んだ件数は利用量の記録にだけ使い、画面へは返さない。
        self.assertNotIn("scanned_receipts", first.json())
        self.assertEqual(record.await_args.kwargs["firestore_reads"], 501)
        self.assertEqual(reassign.call_count, 1)

    @patch("app.api.endpoints._record_activity_safely", new_callable=AsyncMock)
    @patch("app.api.endpoints.update_item_master", return_value={"affected_receipts": 1, "scanned_receipts": 100})
    def test_small_households_can_tidy_up_many_items(self, rename, record):
        # 記録が100件の家計簿では、1回の変更は5分の1回分。品名を1件ずつ直していく整理が、すぐには止まらない。
        with (
            patch.object(settings, "AUTH_REQUIRED", True),
            patch("app.api.endpoints.bulk_edit_limiter", SlidingWindowLimiter(1, 600)),
        ):
            statuses = [self._rename().status_code for _ in range(7)]
        self.assertEqual(statuses, [200] * 5 + [429] * 2)
        self.assertEqual(rename.call_count, 5)

    @patch("app.api.endpoints._record_activity_safely", new_callable=AsyncMock)
    @patch("app.api.endpoints.update_item_master", return_value={"affected_receipts": 0, "scanned_receipts": 0})
    def test_even_an_empty_household_cannot_repeat_without_end(self, rename, record):
        # 記録がなくても、1回の変更は10分の1回分より軽くは数えない。
        with (
            patch.object(settings, "AUTH_REQUIRED", True),
            patch("app.api.endpoints.bulk_edit_limiter", SlidingWindowLimiter(1, 600)),
        ):
            statuses = [self._rename().status_code for _ in range(12)]
        self.assertEqual(statuses, [200] * 10 + [429] * 2)

    @patch("app.api.endpoints._record_activity_safely", new_callable=AsyncMock)
    @patch("app.api.endpoints.update_item_master")
    def test_a_failed_bulk_edit_still_counts_in_full(self, rename, record):
        from app.services.shared_storage import SharedStorageError

        rename.side_effect = SharedStorageError("保存できませんでした。")
        with (
            patch.object(settings, "AUTH_REQUIRED", True),
            patch("app.api.endpoints.bulk_edit_limiter", SlidingWindowLimiter(1, 600)),
        ):
            statuses = [self._rename().status_code for _ in range(2)]
        self.assertEqual(statuses, [503, 429])

    @patch("app.api.endpoints._record_activity_safely", new_callable=AsyncMock)
    @patch("app.api.endpoints.update_item_master", return_value={"affected_receipts": 1, "scanned_receipts": 500})
    def test_renames_and_syncs_are_counted_separately(self, rename, record):
        # まとめての変更を使い切っても、記録の読み込みは止めない（別々に数える）。
        with (
            patch.object(settings, "AUTH_REQUIRED", True),
            patch("app.api.endpoints.bulk_edit_limiter", SlidingWindowLimiter(1, 600)),
            patch("app.api.endpoints.full_sync_limiter", SlidingWindowLimiter(1, 600)),
            patch("app.api.endpoints.list_receipts", return_value=[]),
        ):
            statuses = [self._rename().status_code, self._rename().status_code]
            sync = self.client.get("/api/receipts")
        self.assertEqual(statuses, [200, 429])
        self.assertEqual(sync.status_code, 200)

    @patch("app.api.endpoints._record_activity_safely", new_callable=AsyncMock)
    @patch("app.api.endpoints.update_item_master", return_value={"affected_receipts": 1, "scanned_receipts": 5})
    def test_bulk_edits_are_not_limited_when_login_is_off(self, rename, record):
        # ログインを使わない手元での確認では、全員が同じ利用者として扱われるので制限しない。
        with (
            patch.object(settings, "AUTH_REQUIRED", False),
            patch("app.api.endpoints.bulk_edit_limiter", SlidingWindowLimiter(1, 600)),
        ):
            statuses = [self._rename().status_code for _ in range(3)]
        self.assertEqual(statuses, [200, 200, 200])


class UnexpectedErrorTests(unittest.TestCase):
    def tearDown(self):
        app.dependency_overrides.clear()

    @staticmethod
    def _allowed_origin():
        for middleware in app.user_middleware:
            if middleware.cls.__name__ == "CORSMiddleware":
                origins = middleware.kwargs.get("allow_origins") or []
                if origins and origins[0] != "*":
                    return origins[0]
        return "https://example.test"

    def test_unexpected_error_is_answered_in_a_form_the_browser_can_read(self):
        # 想定外のエラーの返事にも、ブラウザーが読むための印（CORSのヘッダー）が付く。
        # 付いていないと、画面では「通信できません」としか表示できない。
        app.dependency_overrides[require_authorized_user] = lambda: _member()
        with patch("app.api.endpoints.list_household_members", side_effect=RuntimeError("database hiccup")):
            with self.assertLogs("app.main", level="ERROR") as logs:
                response = TestClient(app).get("/api/household/members", headers={"Origin": self._allowed_origin()})

        self.assertEqual(response.status_code, 500)
        self.assertIn("サーバーで問題", response.json()["detail"])
        self.assertIn("access-control-allow-origin", response.headers)
        # 原因は記録に残す（利用者には内部の詳細を見せない）。
        self.assertTrue(any("database hiccup" in line for line in logs.output))
        self.assertNotIn("database hiccup", response.text)

    def test_ordinary_errors_are_left_as_they_are(self):
        app.dependency_overrides[require_authorized_user] = lambda: _member()
        with patch("app.api.endpoints.list_household_members", side_effect=tenant_service.TenantStorageError("読み込めません")):
            response = TestClient(app).get("/api/household/members", headers={"Origin": self._allowed_origin()})
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.json()["detail"], "読み込めません")


class AnalysisQuotaTests(unittest.TestCase):
    def setUp(self):
        self.store = _QuotaStore()
        patches = [
            patch.object(billing_service, "_firestore_client", return_value=self.store),
            patch.object(billing_service, "_run_in_transaction", side_effect=self.store.run),
            patch.object(billing_service, "current_period", return_value=PERIOD),
            patch.object(settings, "MONTHLY_ANALYSIS_IMAGE_LIMIT", 10),
            patch.object(settings, "BILLING_ENABLED", False),
        ]
        for item in patches:
            item.start()
            self.addCleanup(item.stop)

    def test_reading_photos_uses_up_the_monthly_allowance(self):
        first = reserve_analysis_images(HOUSEHOLD, 4)
        second = reserve_analysis_images(HOUSEHOLD, 6)

        self.assertEqual(first, {"reserved": 4, "limit": 10, "used": 4, "period": PERIOD})
        self.assertEqual(second["used"], 10)
        self.assertEqual(self.store.used(), 10)
        # 確認と加算は同じトランザクションの中で行う（同時に届いても上限をすり抜けない）。
        self.assertTrue(all(in_transaction for _, in_transaction in self.store.reads))

    def test_request_beyond_the_allowance_is_refused_and_not_counted(self):
        reserve_analysis_images(HOUSEHOLD, 8)

        with self.assertRaises(AnalysisQuotaExceeded) as caught:
            reserve_analysis_images(HOUSEHOLD, 3)

        self.assertEqual(self.store.used(), 8)
        self.assertEqual((caught.exception.limit, caught.exception.used, caught.exception.requested), (10, 8, 3))
        self.assertIn("残り2枚", str(caught.exception))

    def test_used_up_allowance_tells_when_it_comes_back(self):
        reserve_analysis_images(HOUSEHOLD, 10)
        with self.assertRaises(AnalysisQuotaExceeded) as caught:
            reserve_analysis_images(HOUSEHOLD, 1)
        message = str(caught.exception)
        self.assertIn("上限（10枚）", message)
        self.assertIn("翌月1日", message)
        self.assertIn("手入力", message)

    def test_each_household_has_its_own_allowance(self):
        reserve_analysis_images(HOUSEHOLD, 10)
        other = reserve_analysis_images("home-other", 10)
        self.assertEqual(other["used"], 10)
        self.assertEqual(self.store.used("home-other"), 10)

    def test_a_new_month_starts_from_zero(self):
        reserve_analysis_images(HOUSEHOLD, 10)
        with patch.object(billing_service, "current_period", return_value="2027-01"):
            january = reserve_analysis_images(HOUSEHOLD, 10)
        self.assertEqual(january, {"reserved": 10, "limit": 10, "used": 10, "period": "2027-01"})
        self.assertEqual(self.store.used(period=PERIOD), 10)

    def test_household_can_be_given_a_different_allowance(self):
        self.store.documents[("households", HOUSEHOLD)] = {"name": "大家族", "monthly_image_limit": 25}
        reserve_analysis_images(HOUSEHOLD, 10)
        self.assertEqual(reserve_analysis_images(HOUSEHOLD, 10)["limit"], 25)
        with self.assertRaises(AnalysisQuotaExceeded):
            reserve_analysis_images(HOUSEHOLD, 6)

    def test_household_set_to_zero_is_unlimited_but_still_counted(self):
        self.store.documents[("households", HOUSEHOLD)] = {"monthly_image_limit": 0}
        for _ in range(5):
            reservation = reserve_analysis_images(HOUSEHOLD, 10)
        self.assertEqual(reservation["limit"], 0)
        self.assertEqual(self.store.used(), 50)

    def test_a_mistyped_household_allowance_never_becomes_unlimited(self):
        # マイナス・はい/いいえ・文字・小数など、誤って入れた値は無視して全体の設定（ここでは10枚）を使う。
        # 小数は、切り捨てると 0（無制限）になってしまうものがある。
        for wrong in (-1, -300, False, True, "たくさん", "", [], float("nan"), float("inf"), 0.5, -0.5, 0.9, 25.7):
            with self.subTest(value=wrong):
                self.assertEqual(billing_service.monthly_image_limit({"monthly_image_limit": wrong}), 10)
        # 数値として読める値はそのまま使う。
        self.assertEqual(billing_service.monthly_image_limit({"monthly_image_limit": 25.0}), 25)
        self.assertEqual(billing_service.monthly_image_limit({"monthly_image_limit": "40"}), 40)
        self.assertEqual(billing_service.monthly_image_limit({"monthly_image_limit": 0}), 0)

        self.store.documents[("households", HOUSEHOLD)] = {"monthly_image_limit": -1}
        reserve_analysis_images(HOUSEHOLD, 10)
        with self.assertRaises(AnalysisQuotaExceeded):
            reserve_analysis_images(HOUSEHOLD, 1)

    def test_setting_zero_turns_the_whole_mechanism_off(self):
        with patch.object(settings, "MONTHLY_ANALYSIS_IMAGE_LIMIT", 0):
            self.assertIsNone(reserve_analysis_images(HOUSEHOLD, 10))
        self.assertEqual(self.store.transactions, 0)
        self.assertEqual(self.store.documents, {})

    def test_unused_photos_are_given_back(self):
        reservation = reserve_analysis_images(HOUSEHOLD, 5)
        release_analysis_images(HOUSEHOLD, 2, reservation["period"])
        self.assertEqual(self.store.used(), 3)
        # 0枚なら何も書かない。
        before = dict(self.store.documents)
        release_analysis_images(HOUSEHOLD, 0, reservation["period"])
        self.assertEqual(self.store.documents, before)

    def test_database_trouble_is_reported_as_temporary(self):
        with patch.object(billing_service, "_run_in_transaction", side_effect=RuntimeError("unavailable")):
            with self.assertRaises(BillingStorageError):
                reserve_analysis_images(HOUSEHOLD, 1)

    def test_preflight_reserves_the_allowance(self):
        reservation = assert_analysis_allowed(HOUSEHOLD, requested_images=3)
        self.assertEqual(reservation["reserved"], 3)
        self.assertEqual(self.store.used(), 3)

    @patch("app.services.billing_service.get_household_summary", side_effect=AssertionError("must not be read"))
    def test_preflight_looks_only_at_the_photo_allowance(self, get_summary):
        # 以前は読み取りのたびに利用料金の集計（未精算残高）を読んでいた。金額による停止は廃止したので、もう読まない。
        with patch.object(settings, "BILLING_ENABLED", True):
            reservation = assert_analysis_allowed(HOUSEHOLD, requested_images=2)
        self.assertEqual(reservation["reserved"], 2)
        self.assertEqual(self.store.used(), 2)
        get_summary.assert_not_called()

    def test_months_recorded_by_the_previous_version_keep_their_count(self):
        # 以前の版は quota_images を書かず、解析した枚数（images）だけを記録していた。
        self.assertEqual(
            analysis_quota_status({}, {"images": 4, "ai_requests": 4}),
            {"limit": 10, "used": 4, "remaining": 6},
        )
        # quota_images がある月はそちらを使う（0 でも、images と違っていても）。
        self.assertEqual(analysis_quota_status({}, {"quota_images": 2, "images": 5})["used"], 2)
        self.assertEqual(analysis_quota_status({}, {"quota_images": 0, "images": 5})["used"], 0)
        # 何も記録のない月は 0 枚。
        self.assertEqual(analysis_quota_status({}, {"api_requests": 30})["used"], 0)

    def test_the_month_of_the_switch_counts_photos_already_read(self):
        # 切り替えた月: 以前の版がすでに7枚を記録している（quota_images はまだない）。
        self.store.documents[("households", HOUSEHOLD, "usage_periods", PERIOD)] = {"period": PERIOD, "images": 7}

        reservation = reserve_analysis_images(HOUSEHOLD, 2)

        self.assertEqual(reservation, {"reserved": 2, "limit": 10, "used": 9, "period": PERIOD})
        self.assertEqual(self.store.used(), 9)
        # 以後は quota_images で数える。残りは1枚なので、2枚の依頼は断る。
        with self.assertRaises(AnalysisQuotaExceeded) as caught:
            reserve_analysis_images(HOUSEHOLD, 2)
        self.assertEqual((caught.exception.limit, caught.exception.used), (10, 9))
        self.assertEqual(self.store.used(), 9)
        # 使わなかった分を戻しても、それまでの7枚は消えない。
        release_analysis_images(HOUSEHOLD, 2, reservation["period"])
        self.assertEqual(self.store.used(), 7)

    def test_photo_read_across_the_month_change_is_not_counted_twice(self):
        # 12月の最後に確保した枠で読み、AIの返事が届いて記録したのは1月になってから。その1枚は12月の枠で数えてある。
        reservation = reserve_analysis_images(HOUSEHOLD, 1)
        store = self.store

        class _Applying:
            def set(self, reference, data, merge=False):
                store.apply(reference.path, data, merge)

        with (
            patch.object(settings, "BILLING_ENABLED", True),
            patch.object(billing_service.firestore, "transactional", side_effect=lambda work: work),
            patch.object(billing_service, "_load_or_initialize_storage_state", return_value=({}, False)),
            patch.object(store, "transaction", create=True, return_value=_Applying()),
            patch.object(billing_service, "current_period", return_value="2027-01"),
        ):
            billing_service.record_ai_usage(HOUSEHOLD, {"request_id": "late-reply", "prompt_tokens": 10})
            # 1月は0枚から数える（12月に数えた1枚を、1月にもう一度数えない）。
            january = reserve_analysis_images(HOUSEHOLD, 10)
        self.assertEqual(reservation["used"], 1)
        self.assertEqual(self.store.used(period=PERIOD), 1)
        self.assertEqual(january, {"reserved": 10, "limit": 10, "used": 10, "period": "2027-01"})

    def test_status_shown_to_the_owner(self):
        self.assertEqual(
            analysis_quota_status({}, {"quota_images": 4}),
            {"limit": 10, "used": 4, "remaining": 6},
        )
        self.assertEqual(
            analysis_quota_status({"monthly_image_limit": 3}, {"quota_images": 9}),
            {"limit": 3, "used": 9, "remaining": 0},
        )
        self.assertIsNone(analysis_quota_status({"monthly_image_limit": 0}, {"quota_images": 9}))
        with patch.object(settings, "MONTHLY_ANALYSIS_IMAGE_LIMIT", 0):
            self.assertIsNone(analysis_quota_status({}, {"quota_images": 9}))


@patch("app.api.endpoints._record_ai_usage_safely", new_callable=AsyncMock)
@patch("app.api.endpoints.upload_receipt_image", return_value={"object_name": "receipts/home-test/2026/12/a.jpg", "size_bytes": 4})
@patch("app.api.endpoints.compress_receipt_image")
@patch("app.api.endpoints.analyze_receipt_image", new_callable=AsyncMock)
@patch("app.api.endpoints.category_names", return_value=["食費", "その他"])
@patch("app.api.endpoints.release_analysis_images")
@patch("app.api.endpoints.assert_analysis_allowed")
class AnalysisQuotaEndpointTests(unittest.TestCase):
    def setUp(self):
        self.client = TestClient(app, raise_server_exceptions=False)
        app.dependency_overrides[require_authorized_user] = lambda: _member()

    def tearDown(self):
        app.dependency_overrides.clear()

    @staticmethod
    def _reservation(count, used_before=10, limit=300):
        return {"reserved": count, "limit": limit, "used": used_before + count, "period": PERIOD}

    def test_used_up_allowance_stops_before_any_ai_work(self, allowed, release, names, analyze, compress, upload, record):
        allowed.side_effect = AnalysisQuotaExceeded(300, 300, 1)

        response = self.client.post("/api/receipts/analyze", files=[_image("a.jpg")])

        self.assertEqual(response.status_code, 429)
        self.assertIn("上限（300枚）", response.json()["detail"])
        analyze.assert_not_awaited()
        compress.assert_not_called()
        release.assert_not_called()

    def test_successful_reads_are_counted_and_reported(self, allowed, release, names, analyze, compress, upload, record):
        allowed.return_value = self._reservation(2)
        compress.side_effect = lambda raw: (raw, "image/jpeg")
        analyze.return_value = {"receipts": [{"store": "店", "items": []}], "_usage": {"request_id": "x"}}

        response = self.client.post("/api/receipts/analyze", files=[_image("a.jpg"), _image("b.jpg")])

        self.assertEqual(response.status_code, 200)
        allowed.assert_called_once_with(HOUSEHOLD, 2)
        release.assert_not_called()
        self.assertEqual(response.json()["analysis_quota"], {"limit": 300, "used": 12, "remaining": 288})
        # 処理用の目印は応答に含めない。
        self.assertNotIn("ai_used", response.json()["images"][0])

    def test_photo_that_could_not_be_opened_is_given_back(self, allowed, release, names, analyze, compress, upload, record):
        allowed.return_value = self._reservation(2)

        def fake_compress(raw):
            if raw == b"raw-b.jpg":
                raise ImageInputError("画像を読み込めませんでした。")
            return raw, "image/jpeg"

        compress.side_effect = fake_compress
        analyze.return_value = {"receipts": [{"store": "店", "items": []}], "_usage": {"request_id": "x"}}

        response = self.client.post("/api/receipts/analyze", files=[_image("a.jpg"), _image("b.jpg")])

        self.assertEqual(response.status_code, 200)
        release.assert_called_once_with(HOUSEHOLD, 1, PERIOD)
        self.assertEqual(response.json()["analysis_quota"], {"limit": 300, "used": 11, "remaining": 289})

    def test_ai_that_never_answered_is_given_back(self, allowed, release, names, analyze, compress, upload, record):
        allowed.return_value = self._reservation(1)
        compress.return_value = (b"jpeg", "image/jpeg")
        analyze.side_effect = ReceiptAnalysisError("AI解析サービスに接続できませんでした。")

        response = self.client.post("/api/receipts/analyze", files=[_image("a.jpg")])

        self.assertEqual(response.status_code, 502)
        release.assert_called_once_with(HOUSEHOLD, 1, PERIOD)

    def test_request_that_was_sent_but_never_answered_is_not_given_back(self, allowed, release, names, analyze, compress, upload, record):
        # 返事待ちの時間切れは、AI側で処理が進んで費用がかかっているおそれがある（途中で取り消せない）。
        # 費用の上限を守るため、読み取り枠は戻さない。
        allowed.return_value = self._reservation(1)
        compress.return_value = (b"jpeg", "image/jpeg")
        analyze.side_effect = ReceiptAnalysisError("AIからの返事を受け取れませんでした。", ai_may_have_run=True)

        response = self.client.post("/api/receipts/analyze", files=[_image("a.jpg")])

        self.assertEqual(response.status_code, 502)
        release.assert_not_called()

    def test_ai_answer_that_cost_money_is_not_given_back(self, allowed, release, names, analyze, compress, upload, record):
        allowed.return_value = self._reservation(1)
        compress.return_value = (b"jpeg", "image/jpeg")
        analyze.side_effect = ReceiptAnalysisError("AIの応答をJSONとして解釈できませんでした。", usage={"request_id": "x"})

        response = self.client.post("/api/receipts/analyze", files=[_image("a.jpg")])

        self.assertEqual(response.status_code, 502)
        release.assert_not_called()

    def test_failure_before_reading_gives_everything_back(self, allowed, release, names, analyze, compress, upload, record):
        allowed.return_value = self._reservation(3)
        names.side_effect = RuntimeError("settings unavailable")

        response = self.client.post("/api/receipts/analyze", files=[_image("a.jpg"), _image("b.jpg"), _image("c.jpg")])

        self.assertEqual(response.status_code, 500)
        release.assert_called_once_with(HOUSEHOLD, 3, PERIOD)
        analyze.assert_not_awaited()

    def test_interrupted_reading_keeps_the_reservation(self, allowed, release, names, analyze, compress, upload, record):
        # 途中で打ち切られると、どこまでAIを使ったか分からない。費用の上限を優先して、枠は戻さない。
        allowed.return_value = self._reservation(2)
        with patch("app.api.endpoints._analyze_one_image", new_callable=AsyncMock, side_effect=RuntimeError("interrupted")):
            response = self.client.post("/api/receipts/analyze", files=[_image("a.jpg"), _image("b.jpg")])
        self.assertEqual(response.status_code, 500)
        release.assert_not_called()

    def test_trouble_giving_back_does_not_break_the_result(self, allowed, release, names, analyze, compress, upload, record):
        allowed.return_value = self._reservation(2)
        release.side_effect = BillingStorageError("unavailable")

        def fake_compress(raw):
            if raw == b"raw-b.jpg":
                raise ImageInputError("画像を読み込めませんでした。")
            return raw, "image/jpeg"

        compress.side_effect = fake_compress
        analyze.return_value = {"receipts": [{"store": "店", "items": []}], "_usage": {"request_id": "x"}}

        response = self.client.post("/api/receipts/analyze", files=[_image("a.jpg"), _image("b.jpg")])

        self.assertEqual(response.status_code, 200)
        # 戻せなかった分は使ったままとして知らせる。
        self.assertEqual(response.json()["analysis_quota"]["used"], 12)

    def test_no_allowance_information_when_the_limit_is_off(self, allowed, release, names, analyze, compress, upload, record):
        allowed.return_value = None
        compress.return_value = (b"jpeg", "image/jpeg")
        analyze.return_value = {"receipts": [], "_usage": {}}

        response = self.client.post("/api/receipts/analyze", files=[_image("a.jpg")])

        self.assertEqual(response.status_code, 200)
        self.assertIsNone(response.json()["analysis_quota"])
        release.assert_not_called()


# ===== 送られた画像の受け取り =====
BOUNDARY = "kakeibo-test-boundary"


def _multipart(files, field="files"):
    parts = []
    for name, content in files:
        parts.append(
            (
                f"--{BOUNDARY}\r\n"
                f'Content-Disposition: form-data; name="{field}"; filename="{name}"\r\n'
                "Content-Type: image/jpeg\r\n\r\n"
            ).encode()
            + content
            + b"\r\n"
        )
    parts.append(f"--{BOUNDARY}--\r\n".encode())
    return b"".join(parts)


def _call_app(path, body_chunks, headers=None, cut_off=False):
    """アプリを直接呼ぶ。送信の本文をどこまで読んだかを確かめるために使う。

    cut_off=True のときは、渡した分を送ったところで接続が切れたことにする（続きがあるはずなのに届かない）。
    """
    pending = list(body_chunks)
    state = {"received_bytes": 0, "receive_calls": 0}
    sent = []

    async def receive():
        state["receive_calls"] += 1
        if pending:
            chunk = pending.pop(0)
            state["received_bytes"] += len(chunk)
            return {"type": "http.request", "body": chunk, "more_body": bool(pending) or cut_off}
        return {"type": "http.disconnect"}

    async def send(message):
        sent.append(message)

    all_headers = {"content-type": f"multipart/form-data; boundary={BOUNDARY}"}
    all_headers.update(headers or {})
    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": path,
        "raw_path": path.encode(),
        "query_string": b"",
        "root_path": "",
        "headers": [(key.lower().encode(), value.encode()) for key, value in all_headers.items()],
        "client": ("testclient", 50000),
        "server": ("testserver", 80),
    }
    asyncio.run(app(scope, receive, send))
    status = next(message["status"] for message in sent if message["type"] == "http.response.start")
    body = b"".join(message.get("body", b"") for message in sent if message["type"] == "http.response.body")
    return status, json.loads(body or b"{}"), state


@patch("app.api.endpoints._record_ai_usage_safely", new_callable=AsyncMock)
@patch("app.api.endpoints.upload_receipt_image")
@patch("app.api.endpoints.compress_receipt_image")
@patch("app.api.endpoints.analyze_receipt_image", new_callable=AsyncMock)
@patch("app.api.endpoints.category_names", return_value=["食費", "その他"])
@patch("app.api.endpoints.assert_analysis_allowed", return_value=None)
class UploadGuardTests(unittest.TestCase):
    def setUp(self):
        self.client = TestClient(app)
        app.dependency_overrides[require_authorized_user] = lambda: _member()

    def tearDown(self):
        app.dependency_overrides.clear()

    def test_upload_from_someone_not_logged_in_is_refused_without_reading_it(self, allowed, names, analyze, compress, upload, record):
        app.dependency_overrides.clear()
        body = _multipart([("a.jpg", b"x" * 200000)])
        with (
            patch.object(settings, "AUTH_REQUIRED", True),
            patch.object(settings, "GOOGLE_OAUTH_CLIENT_ID", "test-client-id"),
        ):
            status, payload, state = _call_app(
                "/api/receipts/analyze",
                [body[:1000], body[1000:]],
                {"content-length": str(len(body))},
            )
        self.assertEqual(status, 401)
        self.assertEqual(state["received_bytes"], 0)
        allowed.assert_not_called()

    def test_declared_size_over_the_limit_is_refused_without_reading_it(self, allowed, names, analyze, compress, upload, record):
        body = _multipart([("a.jpg", b"x" * 5000)])
        with patch.object(settings, "ANALYZE_MAX_REQUEST_BYTES", 1000):
            status, payload, state = _call_app(
                "/api/receipts/analyze",
                [body],
                {"content-length": str(len(body))},
            )
        self.assertEqual(status, 413)
        self.assertIn("大きすぎます", payload["detail"])
        self.assertEqual(state["received_bytes"], 0)
        allowed.assert_not_called()

    def test_undeclared_size_is_stopped_while_it_arrives(self, allowed, names, analyze, compress, upload, record):
        # 大きさを申告しない送り方（分割して送る方式）でも、上限を超えた時点で受け取りをやめる。
        body = _multipart([("a.jpg", b"x" * 50000)])
        chunks = [body[index:index + 1000] for index in range(0, len(body), 1000)]
        with patch.object(settings, "ANALYZE_MAX_REQUEST_BYTES", 4000):
            status, payload, state = _call_app("/api/receipts/analyze", chunks)
        self.assertEqual(status, 413)
        self.assertLessEqual(state["received_bytes"], 5000)
        allowed.assert_not_called()
        analyze.assert_not_awaited()

    def test_normal_upload_still_works_when_sent_in_pieces(self, allowed, names, analyze, compress, upload, record):
        compress.side_effect = lambda raw: (raw, "image/jpeg")
        analyze.return_value = {"receipts": [], "_usage": {}}
        body = _multipart([("a.jpg", b"x" * 5000), ("b.jpg", b"y" * 3000)])
        chunks = [body[index:index + 700] for index in range(0, len(body), 700)]

        status, payload, state = _call_app("/api/receipts/analyze", chunks)

        self.assertEqual(status, 200)
        self.assertEqual(payload["total_images"], 2)
        self.assertEqual([image["original_size_bytes"] for image in payload["images"]], [5000, 3000])
        self.assertEqual(state["received_bytes"], len(body))

    def test_broken_upload_is_a_bad_request_not_a_server_error(self, allowed, names, analyze, compress, upload, record):
        # 形式が壊れた送信は、サーバーの故障（500）ではなく、送る側の誤り（400）として返す。
        response = self.client.post(
            "/api/receipts/analyze",
            content=b"this is not a multipart body" * 10,
            headers={"content-type": f"multipart/form-data; boundary={BOUNDARY}"},
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn("受け取れませんでした", response.json()["detail"])
        allowed.assert_not_called()
        analyze.assert_not_awaited()

    def test_upload_cut_off_halfway_is_not_a_server_error(self, allowed, names, analyze, compress, upload, record):
        # 送信の途中で接続が切れた（電波が悪い、画面を閉じた）ときも、故障扱いにせず、枚数も確保しない。
        body = _multipart([("a.jpg", b"x" * 20000)])
        status, payload, state = _call_app(
            "/api/receipts/analyze",
            [body[:3000]],
            {"content-length": str(len(body))},
            cut_off=True,
        )
        self.assertEqual(status, 400)
        self.assertIn("受け取れませんでした", payload["detail"])
        allowed.assert_not_called()
        analyze.assert_not_awaited()

    def test_one_photo_too_many_gets_a_clear_explanation(self, allowed, names, analyze, compress, upload, record):
        response = self.client.post("/api/receipts/analyze", files=[_image(f"{index}.jpg") for index in range(11)])
        self.assertEqual(response.status_code, 400)
        self.assertIn("10枚まで", response.json()["detail"])
        allowed.assert_not_called()

    def test_far_too_many_photos_are_refused(self, allowed, names, analyze, compress, upload, record):
        response = self.client.post("/api/receipts/analyze", files=[_image(f"{index}.jpg") for index in range(40)])
        self.assertEqual(response.status_code, 400)
        self.assertIn("10枚まで", response.json()["detail"])
        allowed.assert_not_called()

    def test_no_photo_is_a_bad_request(self, allowed, names, analyze, compress, upload, record):
        response = self.client.post("/api/receipts/analyze", data={"note": "no files"})
        self.assertEqual(response.status_code, 400)
        self.assertIn("1枚以上", response.json()["detail"])

    def test_single_file_field_name_is_also_accepted(self, allowed, names, analyze, compress, upload, record):
        compress.return_value = (b"jpeg", "image/jpeg")
        analyze.return_value = {"receipts": [], "_usage": {}}
        response = self.client.post("/api/receipts/analyze", files=[("file", ("a.jpg", b"raw", "image/jpeg"))])
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["total_images"], 1)

    def test_non_image_file_is_refused(self, allowed, names, analyze, compress, upload, record):
        response = self.client.post("/api/receipts/analyze", files=[("files", ("a.pdf", b"%PDF", "application/pdf"))])
        self.assertEqual(response.status_code, 400)
        self.assertIn("画像ファイルのみ", response.json()["detail"])
        allowed.assert_not_called()

    def test_one_oversized_photo_is_refused_before_it_is_opened(self, allowed, names, analyze, compress, upload, record):
        with patch.object(settings, "RECEIPT_IMAGE_MAX_UPLOAD_BYTES", 1000):
            response = self.client.post("/api/receipts/analyze", files=[_image("big.jpg", b"x" * 5000)])
        self.assertEqual(response.status_code, 400)
        self.assertIn("画像サイズが上限", response.json()["detail"])
        compress.assert_not_called()
        analyze.assert_not_awaited()


# ===== AIへの依頼 =====
def _ai_body(content='{"receipts": []}', finish_reason="stop"):
    return {
        "id": "gen-1",
        "model": "test-model",
        "usage": {"prompt_tokens": 100, "completion_tokens": 20, "total_tokens": 120, "cost": 0.0002},
        "choices": [{"finish_reason": finish_reason, "message": {"content": content}}],
    }


class _AiResponse:
    def __init__(self, status_code=200, body=None):
        self.status_code = status_code
        self._body = body if body is not None else _ai_body()

    def json(self):
        return self._body

    def raise_for_status(self):
        if self.status_code >= 400:
            request = httpx.Request("POST", ai_service.OPENROUTER_CHAT_URL)
            raise httpx.HTTPStatusError(
                "error",
                request=request,
                response=httpx.Response(self.status_code, request=request),
            )


class _AiClient:
    """AIサービスの代わり。outcomes を順番に返す（例外なら投げる）。"""

    def __init__(self, outcomes):
        self.outcomes = list(outcomes)
        self.payloads = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc_info):
        return False

    async def post(self, url, headers=None, json=None):
        self.payloads.append(json)
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome


class AiRequestTests(unittest.TestCase):
    def _analyze(self, outcomes, **setting_overrides):
        client = _AiClient(outcomes)
        values = {"OPENROUTER_API_KEY": "test-key-not-real", "AI_MAX_OUTPUT_TOKENS": 8000}
        values.update(setting_overrides)
        patches = [patch.object(settings, name, value) for name, value in values.items()]
        patches.append(patch.object(ai_service.httpx, "AsyncClient", return_value=client))
        patches.append(patch.object(ai_service, "AI_RETRY_DELAY_SECONDS", 0))
        for item in patches:
            item.start()
        try:
            try:
                return asyncio.run(analyze_receipt_image(b"jpeg", household_id=HOUSEHOLD)), client
            except ReceiptAnalysisError as exc:
                return exc, client
        finally:
            for item in patches:
                item.stop()

    def test_answer_length_is_capped(self):
        result, client = self._analyze([_AiResponse()])
        self.assertEqual(result["receipts"], [])
        self.assertEqual(client.payloads[0]["max_tokens"], 8000)

    def test_cap_can_be_turned_off(self):
        _, client = self._analyze([_AiResponse()], AI_MAX_OUTPUT_TOKENS=0)
        self.assertNotIn("max_tokens", client.payloads[0])

    def test_answer_cut_off_at_the_cap_is_reported_and_counted_as_used(self):
        result, client = self._analyze([_AiResponse(body=_ai_body('{"receipts": [', "length"))])
        self.assertIsInstance(result, ReceiptAnalysisError)
        self.assertIn("レシートを分けて", str(result))
        # 費用は発生しているので、利用量として記録できるよう残す。
        self.assertEqual(result.usage["total_tokens"], 120)

    def test_busy_service_is_tried_once_more(self):
        result, client = self._analyze([_AiResponse(503), _AiResponse()])
        self.assertEqual(result["receipts"], [])
        self.assertEqual(len(client.payloads), 2)

    def test_connection_failure_is_tried_once_more(self):
        result, client = self._analyze([httpx.ConnectError("refused"), _AiResponse()])
        self.assertEqual(result["receipts"], [])
        self.assertEqual(len(client.payloads), 2)

    def test_it_gives_up_after_the_second_failure(self):
        result, client = self._analyze([_AiResponse(503), _AiResponse(503)])
        self.assertIsInstance(result, ReceiptAnalysisError)
        self.assertEqual(len(client.payloads), 2)
        # 返答を受け取っていないので費用はかかっていない（読み取り枠を戻せるよう、利用量は空のまま）。
        self.assertEqual(result.usage, {})

    def test_error_hidden_in_a_successful_reply_is_tried_once_more(self):
        # AIサービスは、依頼を受け付けた後の失敗を「成功（200）」のまま、エラーだけを載せて返すことがある。
        hidden_error = _AiResponse(body={"error": {"code": 502, "message": "provider failed"}})
        result, client = self._analyze([hidden_error, _AiResponse()])
        self.assertEqual(result["receipts"], [])
        self.assertEqual(len(client.payloads), 2)

    def test_error_hidden_in_a_successful_reply_costs_nothing(self):
        outcomes = [_AiResponse(body={"error": {"code": 502, "message": "provider failed"}}) for _ in range(2)]
        result, client = self._analyze(outcomes)
        self.assertIsInstance(result, ReceiptAnalysisError)
        self.assertEqual(len(client.payloads), 2)
        self.assertIn("HTTP 502", str(result))
        # AIは動いていないので、利用として数えない（読み取り枠は戻る）。
        self.assertEqual(result.usage, {})
        self.assertFalse(result.ai_may_have_run)

    def test_hidden_error_that_did_cost_money_is_counted_and_not_repeated(self):
        body = {
            "error": {"code": 502, "message": "stopped halfway"},
            "usage": {"prompt_tokens": 900, "completion_tokens": 0, "total_tokens": 900, "cost": 0.0001},
        }
        result, client = self._analyze([_AiResponse(body=body), _AiResponse()])
        self.assertIsInstance(result, ReceiptAnalysisError)
        # 費用がかかった形跡があるので、やり直さない（二重の費用を防ぐ）。利用として数える。
        self.assertEqual(len(client.payloads), 1)
        self.assertEqual(result.usage["total_tokens"], 900)

    def test_hidden_error_without_a_number_is_explained_plainly(self):
        result, client = self._analyze([_AiResponse(body={"error": "something went wrong"})])
        self.assertIsInstance(result, ReceiptAnalysisError)
        self.assertEqual(len(client.payloads), 1)
        self.assertNotIn("HTTP", str(result))
        self.assertEqual(result.usage, {})

    def test_hidden_credit_error_is_flagged_for_the_operator(self):
        with self.assertLogs("app.services.ai_service", level="ERROR") as logs:
            result, client = self._analyze([_AiResponse(body={"error": {"code": 402, "message": "no credits"}})])
        self.assertIsInstance(result, ReceiptAnalysisError)
        self.assertEqual(len(client.payloads), 1)
        self.assertTrue(any(ai_service.AI_UNAVAILABLE_LOG_MARKER in line for line in logs.output))
        self.assertIn("手入力", str(result))

    def test_slow_answer_keeps_the_allowance(self):
        # 依頼は送りきっている。AI側では処理が進み、費用がかかっているおそれがあるので、枠は戻さない。
        for failure in (httpx.ReadTimeout("slow"), httpx.ReadError("cut"), httpx.RemoteProtocolError("closed")):
            with self.subTest(failure=type(failure).__name__):
                result, client = self._analyze([failure])
                self.assertIsInstance(result, ReceiptAnalysisError)
                self.assertTrue(result.ai_may_have_run)
                self.assertEqual(result.usage, {})
                self.assertIn("返事を受け取れませんでした", str(result))

    def test_request_that_never_left_gives_the_allowance_back(self):
        # 依頼を送りきる前の失敗。AIは動いていないので、枠は戻してよい。
        for failure in (httpx.ConnectError("refused"), httpx.ConnectTimeout("slow"), httpx.WriteTimeout("slow"), httpx.PoolTimeout("busy")):
            with self.subTest(failure=type(failure).__name__):
                result, client = self._analyze([failure, failure])
                self.assertIsInstance(result, ReceiptAnalysisError)
                self.assertFalse(result.ai_may_have_run)
                self.assertEqual(result.usage, {})
                self.assertIn("接続できませんでした", str(result))

    def test_reply_that_cannot_be_read_keeps_the_allowance(self):
        # 返事は届いたが、形が想定と違って読めなかった。AIが動いたかどうか分からないので、枠は戻さない。
        for body in ({"unexpected": True}, "not an object", {"choices": []}):
            with self.subTest(body=body):
                result, client = self._analyze([_AiResponse(body=body)])
                self.assertIsInstance(result, ReceiptAnalysisError)
                self.assertTrue(result.ai_may_have_run)

    def test_slow_answer_is_not_asked_twice(self):
        # 返事を待っている途中の時間切れは、処理が進んでいるかもしれないのでやり直さない（二重の費用を防ぐ）。
        result, client = self._analyze([httpx.ReadTimeout("slow"), _AiResponse()])
        self.assertIsInstance(result, ReceiptAnalysisError)
        self.assertEqual(len(client.payloads), 1)

    def test_rejected_request_is_not_repeated(self):
        result, client = self._analyze([_AiResponse(400), _AiResponse()])
        self.assertIsInstance(result, ReceiptAnalysisError)
        self.assertEqual(len(client.payloads), 1)
        self.assertIn("HTTP 400", str(result))

    def test_exhausted_credit_or_reached_cap_is_flagged_for_the_operator(self):
        # 402: 前払い残高の不足 / 403: キーや予算の上限到達 / 401: キーの無効。どれも運営者の対応が必要。
        for status_code in (402, 403, 401):
            with self.subTest(status_code=status_code):
                with self.assertLogs("app.services.ai_service", level="ERROR") as logs:
                    result, client = self._analyze([_AiResponse(status_code)])
                self.assertIsInstance(result, ReceiptAnalysisError)
                # やり直しても直らないので、1回で打ち切る。
                self.assertEqual(len(client.payloads), 1)
                # 利用者には手入力を案内し、運営者はログの目印で気づける。
                self.assertIn("手入力", str(result))
                self.assertTrue(any(f"KAKEIBO_AI_UNAVAILABLE OpenRouter returned HTTP {status_code}" in line for line in logs.output))
                # 費用はかかっていないので、読み取り枠を戻せるよう利用量は空のまま。
                self.assertEqual(result.usage, {})

    def test_missing_key_is_flagged_for_the_operator(self):
        # キーが設定されていない（デプロイで設定が外れたなど）ときも、キーの無効と同じ扱いにする。
        with self.assertLogs("app.services.ai_service", level="ERROR") as logs:
            result, client = self._analyze([], OPENROUTER_API_KEY="")
        self.assertIsInstance(result, ReceiptAnalysisError)
        # AIサービスには何も送らない。
        self.assertEqual(client.payloads, [])
        # 利用者には内部向けの文を見せず、手入力を案内する。運営者はログの目印で気づける。
        self.assertIn("手入力", str(result))
        self.assertNotIn("OPENROUTER", str(result))
        self.assertTrue(any("KAKEIBO_AI_UNAVAILABLE OPENROUTER_API_KEY is not configured" in line for line in logs.output))
        # 費用はかかっていないので、読み取り枠を戻せるよう利用量は空のまま。
        self.assertEqual(result.usage, {})
        self.assertFalse(result.ai_may_have_run)

    def test_rate_limited_service_is_explained(self):
        result, client = self._analyze([_AiResponse(429), _AiResponse(429)])
        self.assertIsInstance(result, ReceiptAnalysisError)
        self.assertIn("混み合っています", str(result))


# ===== そのほかの「増え続けない」ための工夫 =====
class PendingSignupThrottleTests(unittest.TestCase):
    def setUp(self):
        tenant_service._pending_refreshed_at.clear()
        self.addCleanup(tenant_service._pending_refreshed_at.clear)

    def test_waiting_person_is_recorded_once_an_hour(self):
        self.assertTrue(tenant_service._should_refresh_pending_request("waiting-1"))
        self.assertFalse(tenant_service._should_refresh_pending_request("waiting-1"))
        self.assertFalse(tenant_service._should_refresh_pending_request("waiting-1"))
        # 別の人は別に数える。
        self.assertTrue(tenant_service._should_refresh_pending_request("waiting-2"))
        # 1時間以上たったら、もう一度だけ書く。
        tenant_service._pending_refreshed_at["waiting-1"] -= tenant_service.PENDING_REFRESH_SECONDS + 1
        self.assertTrue(tenant_service._should_refresh_pending_request("waiting-1"))
        self.assertFalse(tenant_service._should_refresh_pending_request("waiting-1"))

    def test_memory_use_is_bounded(self):
        with patch.object(tenant_service, "PENDING_REFRESH_MAX_ITEMS", 5):
            for index in range(20):
                tenant_service._should_refresh_pending_request(f"waiting-{index}")
        self.assertLessEqual(len(tenant_service._pending_refreshed_at), 5)


class SharedStorageClientTests(unittest.TestCase):
    def setUp(self):
        self._saved = image_storage._shared_storage_client
        image_storage._shared_storage_client = None

    def tearDown(self):
        image_storage._shared_storage_client = self._saved

    def test_one_connection_is_reused(self):
        with patch("google.cloud.storage.Client", side_effect=lambda: MagicMock()) as create:
            first = image_storage._storage_client()
            second = image_storage._storage_client()
        self.assertIs(first, second)
        self.assertEqual(create.call_count, 1)

    def test_failed_connection_is_tried_again_next_time(self):
        with patch("google.cloud.storage.Client", side_effect=RuntimeError("no credentials")):
            with self.assertRaises(image_storage.ImageStorageError):
                image_storage._storage_client()
        with patch("google.cloud.storage.Client", side_effect=lambda: MagicMock()) as create:
            image_storage._storage_client()
        self.assertEqual(create.call_count, 1)


if __name__ == "__main__":
    unittest.main()
