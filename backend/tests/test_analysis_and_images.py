from io import BytesIO
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, patch

from fastapi.testclient import TestClient
from PIL import Image

from app.main import app
from app.services.ai_service import ReceiptAnalysisError, _to_confidence, normalize_receipt_batch
from app.services.image_storage import (
    ImageInputError,
    ImageStorageError,
    clear_thumbnail_cache,
    create_receipt_thumbnail,
    validate_household_image,
)
from app.services.shared_storage import InvalidReceiptError, _check_image_reference
from app.services.tenant_service import _needs_login_record


def _image(name):
    return ("files", (name, f"raw-{name}".encode(), "image/jpeg"))


@patch("app.api.endpoints._record_ai_usage_safely", new_callable=AsyncMock)
@patch("app.api.endpoints.upload_receipt_image")
@patch("app.api.endpoints.compress_receipt_image")
@patch("app.api.endpoints.analyze_receipt_image", new_callable=AsyncMock)
@patch("app.api.endpoints.category_names", return_value=["食費", "その他"])
@patch("app.api.endpoints.assert_analysis_allowed")
class AnalysisEndpointTests(unittest.TestCase):
    def setUp(self):
        self.client = TestClient(app)

    def test_one_failed_image_keeps_the_other_results(self, allowed, names, analyze, compress, upload, record):
        # 並行して解析するので呼ばれる順番は決まらない。画像の中身で結果を決める。
        compress.side_effect = lambda raw: (raw, "image/jpeg")
        upload.return_value = {"object_name": "receipts/family-main/2026/11/a.jpg", "size_bytes": 4}

        async def fake_analyze(image_bytes, **kwargs):
            if image_bytes == b"raw-b.jpg":
                raise ReceiptAnalysisError("AI解析サービスに接続できませんでした。")
            return {"receipts": [{"store": "店A", "items": []}], "_usage": {}}

        analyze.side_effect = fake_analyze
        response = self.client.post("/api/receipts/analyze", files=[_image("a.jpg"), _image("b.jpg")])
        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertEqual(payload["failed_images"], 1)
        self.assertEqual(payload["total_receipts"], 1)
        self.assertEqual([image["filename"] for image in payload["images"]], ["a.jpg", "b.jpg"])
        self.assertEqual(payload["images"][1]["error"], "AI解析サービスに接続できませんでした。")
        self.assertNotIn("status", payload["images"][1])

    def test_all_images_failing_returns_the_error(self, allowed, names, analyze, compress, upload, record):
        compress.return_value = (b"jpeg", "image/jpeg")
        analyze.side_effect = ReceiptAnalysisError("AIの応答をJSONとして解釈できませんでした。")
        response = self.client.post("/api/receipts/analyze", files=[_image("a.jpg")])
        self.assertEqual(response.status_code, 502)
        self.assertEqual(response.json()["detail"], "AIの応答をJSONとして解釈できませんでした。")

    def test_all_images_failing_for_different_reasons_reports_each(self, allowed, names, analyze, compress, upload, record):
        # 1枚目は写真として読めず、残りはAIに送ったあとで時間切れ。最初の1枚の理由だけを返すと、ほかの理由が隠れる。
        unreadable = "画像を読み込めませんでした。JPEGまたはPNGの写真を選んでください。"
        timed_out = "AIからの返事を受け取れませんでした。時間をおいてもう一度お試しください。"

        def fake_compress(raw):
            if raw == b"raw-a.heic":
                raise ImageInputError(unreadable)
            return raw, "image/jpeg"

        compress.side_effect = fake_compress
        analyze.side_effect = ReceiptAnalysisError(timed_out, ai_may_have_run=True)
        response = self.client.post("/api/receipts/analyze", files=[_image("a.heic"), _image("b.jpg"), _image("c.jpg")])
        self.assertEqual(response.status_code, 502)
        self.assertEqual(response.json()["detail"], f"1枚目: {unreadable} 2・3枚目: {timed_out}")
        # 理由が全部同じなら、これまでどおりその説明だけを返す。
        response = self.client.post("/api/receipts/analyze", files=[_image("b.jpg"), _image("c.jpg")])
        self.assertEqual(response.status_code, 502)
        self.assertEqual(response.json()["detail"], timed_out)

    def test_unreadable_image_is_a_bad_request(self, allowed, names, analyze, compress, upload, record):
        compress.side_effect = ImageInputError("画像を読み込めませんでした。JPEGまたはPNGの写真を選んでください。")
        response = self.client.post("/api/receipts/analyze", files=[_image("a.heic")])
        self.assertEqual(response.status_code, 400)
        analyze.assert_not_awaited()

    def test_image_without_receipts_is_not_stored(self, allowed, names, analyze, compress, upload, record):
        compress.return_value = (b"jpeg", "image/jpeg")
        analyze.return_value = {"receipts": [], "_usage": {}}
        response = self.client.post("/api/receipts/analyze", files=[_image("a.jpg")])
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["total_receipts"], 0)
        upload.assert_not_called()


class HouseholdImageTests(unittest.TestCase):
    def test_own_household_folder_is_accepted(self):
        name = "receipts/personal-abc/2026/11/x.jpg"
        self.assertEqual(validate_household_image(name, "personal-abc"), name)

    def test_other_household_folder_is_rejected(self):
        with self.assertRaises(ImageStorageError):
            validate_household_image("receipts/personal-other/2026/11/x.jpg", "personal-abc")

    def test_prefix_of_another_household_id_is_rejected(self):
        with self.assertRaises(ImageStorageError):
            validate_household_image("receipts/personal-abcdef/2026/11/x.jpg", "personal-abc")

    def test_legacy_family_images_stay_readable(self):
        name = "receipts/2026/08/old.jpg"
        self.assertEqual(validate_household_image(name, "family-main"), name)
        with self.assertRaises(ImageStorageError):
            validate_household_image(name, "personal-abc")

    def test_receipt_cannot_point_at_another_households_image(self):
        with self.assertRaises(InvalidReceiptError):
            _check_image_reference("personal-abc", {"object_name": "receipts/family-main/2026/11/x.jpg"})
        _check_image_reference("personal-abc", None)
        _check_image_reference("personal-abc", {"object_name": "receipts/personal-abc/2026/11/x.jpg"})

    @patch("app.api.endpoints.create_receipt")
    def test_foreign_image_reference_is_a_bad_request(self, create_receipt):
        create_receipt.side_effect = InvalidReceiptError("この家計簿で読み取った画像ではありません。")
        response = TestClient(app).post("/api/receipts", json={
            "date": "2026-11-05T12:00:00",
            "store": "店",
            "items": [{"name": "牛乳", "price": 200, "quantity": 1, "category": "食費"}],
        })
        self.assertEqual(response.status_code, 400)


class AiNormalizationTests(unittest.TestCase):
    def test_confidence_accepts_common_formats(self):
        self.assertEqual(_to_confidence(0.93), 0.93)
        self.assertEqual(_to_confidence("0.5"), 0.5)
        self.assertEqual(_to_confidence(93), 0.93)
        self.assertEqual(_to_confidence("88%"), 0.88)
        self.assertEqual(_to_confidence("high"), 0.0)
        self.assertEqual(_to_confidence(None), 0.0)
        self.assertEqual(_to_confidence(250), 1.0)

    def test_odd_confidence_does_not_break_the_batch(self):
        batch = normalize_receipt_batch({"receipts": [{"store": "店", "total": 100, "confidence": "high", "items": []}]})
        self.assertEqual(batch["receipts"][0]["confidence"], 0.0)

    def test_bare_list_of_receipts_is_accepted(self):
        # 「receipts」で包まずに、レシートの配列だけが返ってきた場合も読み取る。
        batch = normalize_receipt_batch([
            {"store": "店A", "total": 100, "items": [{"name": "a", "price": 100, "quantity": 1}]},
            "レシートではない要素",
            {"store": "店B", "total": 200, "items": []},
        ])
        self.assertEqual([receipt["store"] for receipt in batch["receipts"]], ["店A", "店B"])
        self.assertEqual(batch["receipts"][0]["total"], 100)
        self.assertEqual(len(batch["receipts"][0]["items"]), 1)
        # 空の配列や、レシートではない返事は、これまでどおり「レシートなし」。
        self.assertEqual(normalize_receipt_batch([]), {"receipts": []})
        self.assertEqual(normalize_receipt_batch("なし"), {"receipts": []})


class LoginRecordTests(unittest.TestCase):
    PROFILE = {"email": "a@example.com", "name": "A", "picture": "", "is_admin": False}

    def test_recent_login_with_same_profile_is_not_rewritten(self):
        stored = {**self.PROFILE, "last_login_at": datetime.now(timezone.utc) - timedelta(minutes=5)}
        self.assertFalse(_needs_login_record(stored, self.PROFILE))

    def test_old_login_or_changed_profile_is_written(self):
        old = {**self.PROFILE, "last_login_at": datetime.now(timezone.utc) - timedelta(hours=2)}
        self.assertTrue(_needs_login_record(old, self.PROFILE))
        renamed = {**self.PROFILE, "last_login_at": datetime.now(timezone.utc), "name": "旧名"}
        self.assertTrue(_needs_login_record(renamed, self.PROFILE))
        self.assertTrue(_needs_login_record(dict(self.PROFILE), self.PROFILE))


class ThumbnailEndpointTests(unittest.TestCase):
    def setUp(self):
        clear_thumbnail_cache()
        self.client = TestClient(app)

    def tearDown(self):
        clear_thumbnail_cache()

    def _sample_jpeg(self, width=1200, height=1600):
        buf = BytesIO()
        Image.new("RGB", (width, height), color=(240, 240, 240)).save(buf, format="JPEG", quality=90)
        return buf.getvalue()

    def test_create_receipt_thumbnail_shrinks_large_image(self):
        raw = self._sample_jpeg(1200, 1600)
        thumb_bytes, mime = create_receipt_thumbnail(raw, max_dimension=480)
        self.assertEqual(mime, "image/jpeg")
        with Image.open(BytesIO(thumb_bytes)) as img:
            self.assertLessEqual(max(img.size), 480)

    @patch("app.api.endpoints.download_receipt_image")
    @patch("app.api.endpoints.get_receipt")
    def test_thumbnail_endpoint_resizes_and_caches(self, get_receipt, download_receipt_image):
        raw = self._sample_jpeg(1200, 1600)
        get_receipt.return_value = {"image_storage": {"object_name": "receipts/family-main/2026/11/sample.jpg"}}
        download_receipt_image.return_value = (raw, "image/jpeg")

        first = self.client.get("/api/receipts/r1/image?thumb=1")
        self.assertEqual(first.status_code, 200)
        self.assertEqual(first.headers["content-type"], "image/jpeg")
        with Image.open(BytesIO(first.content)) as img:
            self.assertLessEqual(max(img.size), 480)
        self.assertEqual(download_receipt_image.call_count, 1)

        second = self.client.get("/api/receipts/r1/image?thumb=1")
        self.assertEqual(second.status_code, 200)
        self.assertEqual(second.content, first.content)
        self.assertEqual(download_receipt_image.call_count, 1)


if __name__ == "__main__":
    unittest.main()
