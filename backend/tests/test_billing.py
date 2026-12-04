"""利用状況（AI読み取りの枚数と費用の目安）のAPI。利用料の請求・精算・PayPayのQRコードは廃止した。"""

import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

from app.auth import AuthenticatedUser, require_authorized_user
from app.config import settings
from app.main import app
from app.services.billing_service import (
    BillingStorageError,
    HouseholdNotFound,
    calculate_costs,
    normalize_period,
)


def _user(**overrides):
    values = {
        "subject": "owner",
        "email": "owner@example.com",
        "household_id": "family-main",
        "household_name": "わが家",
        "household_role": "owner",
    }
    values.update(overrides)
    return AuthenticatedUser(**values)


def _admin():
    return _user(subject="admin", email="admin@example.com", is_admin=True, household_id="admin-home", household_name="管理者家計簿")


class UsageCostTests(unittest.TestCase):
    def test_cost_is_the_estimate_itself_with_nothing_added(self):
        with patch.object(settings, "BILLING_USD_JPY_RATE", 150.0):
            costs = calculate_costs({"ai_cost_usd": 0.01}, {})
        self.assertEqual(costs["components_jpy"]["ai"], 1.5)
        self.assertEqual(costs["estimated_cost_jpy"], 1.5)
        # 請求のための金額（上乗せ・切り上げ）は、もう計算しない。
        self.assertEqual(sorted(costs), ["components_jpy", "estimated_cost_jpy", "usd_jpy_rate"])

    def test_every_kind_of_usage_is_included_in_the_estimate(self):
        with patch.object(settings, "BILLING_USD_JPY_RATE", 150.0):
            costs = calculate_costs(
                {
                    "ai_cost_usd": 0.01,
                    "cloud_run_ms": 60_000,
                    "api_requests": 1000,
                    "firestore_reads_estimate": 100_000,
                    "gcs_uploads": 1000,
                },
                {"storage_bytes_current": 1024 ** 3},
            )
        components = costs["components_jpy"]
        self.assertTrue(all(components[name] > 0 for name in ("ai", "cloud_run", "firestore", "storage")))
        self.assertEqual(costs["estimated_cost_jpy"], round(sum(components.values()), 2))

    def test_period_must_be_year_month(self):
        self.assertEqual(normalize_period("2026-08"), "2026-08")
        with self.assertRaises(ValueError):
            normalize_period("2026-13")


class UsageApiTests(unittest.TestCase):
    def setUp(self):
        self.client = TestClient(app)
        app.dependency_overrides[require_authorized_user] = lambda: _user()

    def tearDown(self):
        app.dependency_overrides.clear()

    @patch("app.api.endpoints.get_household_summary")
    def test_owner_can_view_household_usage(self, get_summary):
        get_summary.return_value = {
            "period": "2026-08",
            "household": {"id": "family-main", "name": "わが家", "owner_email": "owner@example.com"},
            "usage": {"images": 12},
            "costs": {"estimated_cost_jpy": 7.8},
            "analysis_quota": {"limit": 300, "used": 12, "remaining": 288},
        }
        response = self.client.get("/api/billing/summary?period=2026-08")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["costs"]["estimated_cost_jpy"], 7.8)
        self.assertEqual(response.json()["analysis_quota"]["remaining"], 288)
        self.assertEqual(get_summary.call_args.args, ("family-main", "2026-08"))

    def test_member_cannot_view_household_usage(self):
        app.dependency_overrides[require_authorized_user] = lambda: _user(subject="member", household_role="member")
        response = self.client.get("/api/billing/summary?period=2026-08")
        self.assertEqual(response.status_code, 403)

    def test_wrong_month_is_a_bad_request(self):
        with patch.object(settings, "BILLING_ENABLED", False):
            response = self.client.get("/api/billing/summary?period=2026-13")
        self.assertEqual(response.status_code, 400)

    @patch("app.api.endpoints.list_household_summaries")
    def test_only_the_administrator_sees_every_household(self, list_summaries):
        list_summaries.return_value = {"period": "2026-08", "households": [], "total_estimated_cost_jpy": 0, "image_limit_default": 300}
        refused = self.client.get("/api/admin/billing/households?period=2026-08")
        self.assertEqual(refused.status_code, 403)
        list_summaries.assert_not_called()

        app.dependency_overrides[require_authorized_user] = _admin
        allowed = self.client.get("/api/admin/billing/households?period=2026-08")
        self.assertEqual(allowed.status_code, 200)
        self.assertEqual(allowed.json()["image_limit_default"], 300)

    def test_payment_code_addresses_no_longer_exist(self):
        app.dependency_overrides[require_authorized_user] = _admin
        shown = self.client.get("/api/billing/payment-qr")
        registered = self.client.post(
            "/api/admin/billing/payment-qr",
            files=[("file", ("qr.png", b"png-bytes", "image/png"))],
        )
        self.assertEqual((shown.status_code, registered.status_code), (404, 404))


class HouseholdImageLimitApiTests(unittest.TestCase):
    """管理者が、家計簿ごとの「1か月にAIで読み取れる枚数」を変える。"""

    ADDRESS = "/api/admin/billing/households/friend-home"

    def setUp(self):
        self.client = TestClient(app)
        app.dependency_overrides[require_authorized_user] = _admin

    def tearDown(self):
        app.dependency_overrides.clear()

    @patch("app.api.endpoints.set_household_image_limit")
    def test_administrator_can_change_the_limit_of_another_household(self, set_limit):
        set_limit.return_value = {
            "period": "2026-08",
            "household": {"id": "friend-home"},
            "analysis_quota": {"limit": 50, "used": 3, "remaining": 47},
            "image_limit": {"default": 300, "household": 50},
        }
        response = self.client.patch(self.ADDRESS, json={"monthly_image_limit": 50})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["image_limit"], {"default": 300, "household": 50})
        self.assertEqual(set_limit.call_args.args, ("friend-home", 50))
        self.assertEqual(set_limit.call_args.kwargs["admin"].subject, "admin")

    @patch("app.api.endpoints.set_household_image_limit", return_value={"image_limit": {"default": 300, "household": None}})
    def test_null_returns_the_household_to_the_standard_limit(self, set_limit):
        response = self.client.patch(self.ADDRESS, json={"monthly_image_limit": None})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(set_limit.call_args.args, ("friend-home", None))

    @patch("app.api.endpoints.set_household_image_limit")
    def test_request_without_the_limit_is_refused(self, set_limit):
        # 以前の画面が送っていた形（金額の上限と残高）。「標準に戻す」と取り違えない。
        old_form = self.client.patch(
            self.ADDRESS,
            json={"usage_limit_jpy": 1000, "outstanding_balance_jpy": 0, "note": "支払確認"},
        )
        empty = self.client.patch(self.ADDRESS, json={})
        self.assertEqual((old_form.status_code, empty.status_code), (422, 422))
        set_limit.assert_not_called()

    @patch("app.api.endpoints.set_household_image_limit")
    def test_limits_that_are_not_whole_numbers_in_range_are_refused(self, set_limit):
        for wrong in (0, -1, 100_001, "50", 12.5, True):
            with self.subTest(wrong=wrong):
                response = self.client.patch(self.ADDRESS, json={"monthly_image_limit": wrong})
                self.assertEqual(response.status_code, 422)
        set_limit.assert_not_called()

    @patch("app.api.endpoints.set_household_image_limit")
    def test_only_the_administrator_can_change_it(self, set_limit):
        app.dependency_overrides[require_authorized_user] = lambda: _user()
        response = self.client.patch(self.ADDRESS, json={"monthly_image_limit": 50})
        self.assertEqual(response.status_code, 403)
        set_limit.assert_not_called()

    @patch("app.api.endpoints.set_household_image_limit", side_effect=HouseholdNotFound("家計簿が見つかりません。"))
    def test_unknown_household_is_not_found(self, set_limit):
        response = self.client.patch(self.ADDRESS, json={"monthly_image_limit": 50})
        self.assertEqual(response.status_code, 404)
        self.assertEqual(response.json()["detail"], "家計簿が見つかりません。")

    @patch("app.api.endpoints.set_household_image_limit", side_effect=BillingStorageError("読み取り上限を保存できませんでした。"))
    def test_database_trouble_is_reported_as_temporary(self, set_limit):
        response = self.client.patch(self.ADDRESS, json={"monthly_image_limit": 50})
        self.assertEqual(response.status_code, 503)


class DatabaseConnectionMessageTests(unittest.TestCase):
    """データベースへつなげないときの案内に、廃止した「利用料金」という言葉を出さない。"""

    def setUp(self):
        self.client = TestClient(app)
        app.dependency_overrides[require_authorized_user] = _admin

    def tearDown(self):
        app.dependency_overrides.clear()

    def test_connection_trouble_is_explained_without_mentioning_a_fee(self):
        database = patch("app.services.billing_service.firestore.Client", side_effect=RuntimeError("no credentials"))
        with patch.object(settings, "BILLING_ENABLED", True), patch("app.services.billing_service._client", None), database:
            answers = [
                self.client.get("/api/billing/summary"),
                self.client.get("/api/admin/billing/households"),
                self.client.patch("/api/admin/billing/households/friend-home", json={"monthly_image_limit": 50}),
            ]
        for answer in answers:
            self.assertEqual(answer.status_code, 503)
            self.assertNotIn("料金", answer.json()["detail"])
            self.assertEqual(
                answer.json()["detail"],
                "利用状況のデータベースへ接続できませんでした。少し待ってからもう一度お試しください。",
            )


if __name__ == "__main__":
    unittest.main()
