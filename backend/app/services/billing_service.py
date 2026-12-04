"""Household-scoped monthly usage and conservative cost estimates.

利用料の請求や精算は行わない。運営者が費用を見張るためと、家計簿のオーナーに利用状況を見せるための記録。
使いすぎを止める仕組みは「1か月にAIで読み取れる写真の枚数」だけ。
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import hashlib
import logging
import math
import re
import threading
import time
import uuid
from typing import Any, Dict, List, Optional, Tuple

from google.api_core.exceptions import NotFound
from google.cloud import firestore

from app.config import settings


HOUSEHOLDS = "households"
USAGE_PERIODS = "usage_periods"
USAGE_EVENTS = "usage_events"
BILLING_STATE = "billing_state"
CURRENT_STATE = "current"
JST = timezone(timedelta(hours=9))
logger = logging.getLogger(__name__)

# 利用量（APIの回数や読み取り件数）は、リクエストのたびに保存せず、家計簿ごとにためてからまとめて保存する。
# リクエストごとに書き込むと、利用者が増えるほど書き込み回数と待ち時間がそのまま増えるため。
ACTIVITY_FLUSH_INTERVAL_SECONDS = 60.0
ACTIVITY_FLUSH_MAX_EVENTS = 25
# ほかの家計簿の「保存待ち」を、1回のリクエストのついでに書き出す上限（待ち時間を伸ばさないため）。
ACTIVITY_SWEEP_LIMIT = 4
ACTIVITY_FIELDS = (
    "cloud_run_ms",
    "api_requests",
    "firestore_reads_estimate",
    "firestore_writes_estimate",
    "firestore_deletes_estimate",
    "gcs_downloads",
    "gcs_download_bytes",
    "storage_bytes_deleted",
)
# 管理者向けの全家計簿一覧を作るときに、同時に読みに行く数。
ADMIN_SUMMARY_WORKERS = 8

_client: Optional[firestore.Client] = None
_client_lock = threading.Lock()
_activity_lock = threading.Lock()
# (家計簿ID, 対象月) -> ためている利用量。追加した順に並ぶので、先頭ほど古い。
_activity_buffer: Dict[Tuple[str, str], Dict[str, float]] = {}


class BillingStorageError(RuntimeError):
    """Raised when usage data cannot be read or written."""


class HouseholdNotFound(BillingStorageError):
    """Raised when the household to read or change does not exist."""


class AnalysisQuotaExceeded(RuntimeError):
    """Raised before AI work when the household has used up this month's photo allowance."""

    def __init__(self, limit: int, used: int, requested: int = 1):
        remaining = max(0, limit - used)
        if remaining <= 0:
            message = (
                f"今月のAI読み取りは上限（{limit}枚）に達しました。翌月1日から再び使えます。"
                "手入力での記録は引き続き使えます。"
            )
        else:
            message = f"今月のAI読み取りは残り{remaining}枚です（上限{limit}枚）。枚数を減らしてもう一度お試しください。"
        super().__init__(message)
        self.limit = limit
        self.used = used
        self.requested = requested


def _firestore_client() -> firestore.Client:
    global _client
    if _client is None:
        with _client_lock:
            if _client is None:
                try:
                    _client = firestore.Client(database=settings.FIRESTORE_DATABASE)
                except Exception as exc:
                    raise BillingStorageError(
                        "利用状況のデータベースへ接続できませんでした。少し待ってからもう一度お試しください。"
                    ) from exc
    return _client


def current_period() -> str:
    return datetime.now(JST).strftime("%Y-%m")


def normalize_period(value: str = "") -> str:
    period = str(value or current_period()).strip()
    match = re.fullmatch(r"(20\d{2})-(0[1-9]|1[0-2])", period)
    if not match:
        raise ValueError("対象月はYYYY-MM形式で指定してください。")
    return period


def _as_number(value: Any, default: float = 0.0) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _as_int(value: Any, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _json_value(value: Any) -> Any:
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, dict):
        return {key: _json_value(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_json_value(item) for item in value]
    return value


def _period_ref(client: firestore.Client, household_id: str, period: str) -> Any:
    return client.collection(HOUSEHOLDS).document(household_id).collection(USAGE_PERIODS).document(period)


def _state_ref(client: firestore.Client, household_id: str) -> Any:
    return client.collection(HOUSEHOLDS).document(household_id).collection(BILLING_STATE).document(CURRENT_STATE)


def _load_or_initialize_storage_state(
    client: firestore.Client,
    household_id: str,
) -> tuple[Dict[str, Any], bool]:
    """Initialize current image bytes once from existing household receipts."""
    state_ref = _state_ref(client, household_id)
    snapshot = state_ref.get()
    if snapshot.exists:
        return snapshot.to_dict() or {}, False

    stored_bytes = 0
    object_names = set()
    receipts = (
        client.collection(HOUSEHOLDS)
        .document(household_id)
        .collection("receipts")
        .stream()
    )
    for receipt_snapshot in receipts:
        receipt = receipt_snapshot.to_dict() or {}
        storage = receipt.get("image_storage") or {}
        if not isinstance(storage, dict):
            continue
        object_name = str(storage.get("object_name") or "").strip()
        if not object_name or object_name in object_names:
            continue
        object_names.add(object_name)
        stored_bytes += max(0, _as_int(storage.get("size_bytes")))

    @firestore.transactional
    def initialize(transaction: Any) -> bool:
        current = state_ref.get(transaction=transaction)
        if current.exists:
            return False
        transaction.set(state_ref, {
            "storage_bytes_current": stored_bytes,
            "metering_started_at": firestore.SERVER_TIMESTAMP,
            "storage_initialized_at": firestore.SERVER_TIMESTAMP,
            "updated_at": firestore.SERVER_TIMESTAMP,
        })
        return True

    initialized = bool(initialize(client.transaction()))
    return state_ref.get().to_dict() or {}, initialized


def calculate_costs(
    stats: Dict[str, Any], state: Dict[str, Any],
) -> Dict[str, Any]:
    """Calculate a catalog-rate estimate before shared Google Cloud free tiers."""
    seconds = math.ceil(max(0.0, _as_number(stats.get("cloud_run_ms"))) / 100.0) / 10.0
    requests = max(0, _as_int(stats.get("api_requests")))
    reads = max(0, _as_int(stats.get("firestore_reads_estimate")))
    writes = max(0, _as_int(stats.get("firestore_writes_estimate")))
    deletes = max(0, _as_int(stats.get("firestore_deletes_estimate")))
    uploads = max(0, _as_int(stats.get("gcs_uploads")))
    downloads = max(0, _as_int(stats.get("gcs_downloads")))
    downloaded_bytes = max(0, _as_int(stats.get("gcs_download_bytes")))
    stored_bytes = max(0, _as_int(state.get("storage_bytes_current")))

    ai_usd = max(0.0, _as_number(stats.get("ai_cost_usd")))
    cloud_run_usd = (
        seconds * settings.BILLING_CLOUD_RUN_VCPU * settings.BILLING_CLOUD_RUN_CPU_USD_PER_SECOND
        + seconds * settings.BILLING_CLOUD_RUN_MEMORY_GIB * settings.BILLING_CLOUD_RUN_MEMORY_USD_PER_GIB_SECOND
        + requests / 1_000_000 * settings.BILLING_CLOUD_RUN_REQUEST_USD_PER_MILLION
    )
    firestore_usd = (
        reads / 100_000 * settings.BILLING_FIRESTORE_READ_USD_PER_100K
        + writes / 100_000 * settings.BILLING_FIRESTORE_WRITE_USD_PER_100K
        + deletes / 100_000 * settings.BILLING_FIRESTORE_DELETE_USD_PER_100K
    )
    storage_usd = (
        stored_bytes / (1024 ** 3) * settings.BILLING_GCS_STORAGE_USD_PER_GIB_MONTH
        + uploads / 1000 * settings.BILLING_GCS_CLASS_A_USD_PER_1000
        + downloads / 1000 * settings.BILLING_GCS_CLASS_B_USD_PER_1000
        + downloaded_bytes / (1024 ** 3) * settings.BILLING_GCS_EGRESS_USD_PER_GIB
    )
    exchange_rate = max(0.0, settings.BILLING_USD_JPY_RATE)
    cost_jpy = {
        "ai": round(ai_usd * exchange_rate, 4),
        "cloud_run": round(cloud_run_usd * exchange_rate, 4),
        "firestore": round(firestore_usd * exchange_rate, 4),
        "storage": round(storage_usd * exchange_rate, 4),
    }
    return {
        "usd_jpy_rate": exchange_rate,
        "components_jpy": cost_jpy,
        "estimated_cost_jpy": round(sum(cost_jpy.values()), 2),
    }


def _period_cost_map(
    client: firestore.Client,
    household_id: str,
    state: Dict[str, Any],
) -> Dict[str, Dict[str, Any]]:
    """Calculate each tracked month with an end-of-month storage approximation."""
    snapshots = list(
        client.collection(HOUSEHOLDS)
        .document(household_id)
        .collection(USAGE_PERIODS)
        .stream()
    )
    entries = sorted(
        ((snapshot.id, snapshot.to_dict() or {}) for snapshot in snapshots),
        key=lambda item: item[0],
    )
    net_delta = sum(
        max(0, _as_int(stats.get("storage_bytes_added")))
        - max(0, _as_int(stats.get("storage_bytes_deleted")))
        for _, stats in entries
    )
    current_bytes = max(0, _as_int(state.get("storage_bytes_current")))
    running_bytes = max(0, current_bytes - net_delta)
    costs_by_period: Dict[str, Dict[str, Any]] = {}
    for period, stats in entries:
        running_bytes = max(
            0,
            running_bytes
            + max(0, _as_int(stats.get("storage_bytes_added")))
            - max(0, _as_int(stats.get("storage_bytes_deleted"))),
        )
        costs_by_period[period] = calculate_costs(
            stats,
            {"storage_bytes_current": running_bytes},
        )

    active_period = current_period()
    if active_period not in costs_by_period:
        costs_by_period[active_period] = calculate_costs(
            {},
            {"storage_bytes_current": current_bytes},
        )
    return costs_by_period


def _period_costs(
    client: firestore.Client,
    household_id: str,
    period: str,
    stats: Dict[str, Any],
    state: Dict[str, Any],
) -> Dict[str, Any]:
    """選択した月の費用の目安。

    今月の分は、現在の画像の保存量でそのまま計算する（ほかの月の記録を読まない）。
    過去の月は、その月末時点の保存量を出すために、記録のある全部の月を読む。
    """
    if period == current_period():
        return calculate_costs(stats, state)
    costs_by_period = _period_cost_map(client, household_id, state)
    return costs_by_period.get(period) or calculate_costs(stats, {"storage_bytes_current": 0})


SUMMARY_READ_ERROR = "利用状況を読み込めませんでした。少し待ってからもう一度お試しください。"


def get_household_summary(
    household_id: str,
    period: str = "",
    *,
    household: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Usage and estimated running cost of one household for one month.

    ``household`` can be passed in by a caller that has already read it
    (the administrator list), so it is not read again for every household.
    """
    period = normalize_period(period)
    if not settings.BILLING_ENABLED:
        household = {"name": "家計簿", "owner_email": ""}
        stats: Dict[str, Any] = {}
        state: Dict[str, Any] = {}
        costs = calculate_costs(stats, state)
    else:
        client = _firestore_client()
        # このサーバーにたまっている保存待ちの利用量を先に書き出し、表示に反映する。
        try:
            flush_cloud_activity(household_id)
        except Exception:
            logger.warning("Buffered usage could not be written before reading a summary", exc_info=True)
        # データベースの一時的な不調は「想定外のエラー」にせず、少し待てば直る問題として伝える。
        try:
            if household is None:
                household_snapshot = client.collection(HOUSEHOLDS).document(household_id).get()
                if not household_snapshot.exists:
                    raise HouseholdNotFound("家計簿が見つかりません。")
                household = household_snapshot.to_dict() or {}
            stats = _period_ref(client, household_id, period).get().to_dict() or {}
            state, _ = _load_or_initialize_storage_state(client, household_id)
            costs = _period_costs(client, household_id, period, stats, state)
        except BillingStorageError:
            raise
        except Exception as exc:
            logger.warning("Usage summary could not be read", exc_info=True)
            raise BillingStorageError(SUMMARY_READ_ERROR) from exc

    return {
        "period": period,
        "household": {
            "id": household_id,
            "name": str(household.get("name") or "家計簿"),
            "owner_email": str(household.get("owner_email") or ""),
        },
        "usage": {
            "ai_requests": max(0, _as_int(stats.get("ai_requests"))),
            "ai_failed_requests": max(0, _as_int(stats.get("ai_failed_requests"))),
            "prompt_tokens": max(0, _as_int(stats.get("prompt_tokens"))),
            "completion_tokens": max(0, _as_int(stats.get("completion_tokens"))),
            "reasoning_tokens": max(0, _as_int(stats.get("reasoning_tokens"))),
            "total_tokens": max(0, _as_int(stats.get("total_tokens"))),
            "images": max(0, _as_int(stats.get("images"))),
            "receipts_detected": max(0, _as_int(stats.get("receipts_detected"))),
            "api_requests": max(0, _as_int(stats.get("api_requests"))),
            "storage_bytes_current": max(0, _as_int(state.get("storage_bytes_current"))),
        },
        "costs": costs,
        # 選択月にAIで読み取った枚数と上限（上限がないとき・利用量の記録を使っていないときは None）。
        "analysis_quota": analysis_quota_status(household, stats) if settings.BILLING_ENABLED else None,
        # 読み取り枚数の上限の設定。default は全体の設定（0 は上限そのものを使っていない）、
        # household は家計簿ごとの設定（なければ None。0 はその家計簿だけ上限なし）。
        "image_limit": {
            "default": max(0, int(settings.MONTHLY_ANALYSIS_IMAGE_LIMIT)),
            "household": _image_limit_override(household),
        },
        "estimate_note": (
            "選択月の利用量から計算した、運営にかかる費用の目安です。利用料として請求するものではありません。"
            "AIは実費、サーバーなどは東京リージョンの公開単価による概算で、無料枠を差し引く前の金額です。"
        ),
        "metering_started": _json_value(state.get("metering_started_at")),
    }


# ===== 1か月に読み取れる写真の枚数（家計簿ごとの費用の天井） =====
QUOTA_FIELD = "quota_images"


def monthly_image_limit(household: Dict[str, Any]) -> int:
    """その家計簿が1か月にAIで読み取れる写真の枚数（0は無制限）。

    家計簿ごとの設定（monthly_image_limit）があればそれを使い、なければ全体の設定を使う。
    家計簿ごとの設定は、管理者の画面（全家計簿の利用状況と読み取り上限）から変えられる。
    """
    override = _image_limit_override(household)
    return max(0, int(settings.MONTHLY_ANALYSIS_IMAGE_LIMIT)) if override is None else override


def _image_limit_override(household: Dict[str, Any]) -> Optional[int]:
    """家計簿ごとの設定（monthly_image_limit）。入っていない、または正しく読めないときは None。

    はい/いいえの値、数値として読めない値、マイナスの値、小数は入力の誤りとみなし、設定なしとして扱う
    （誤って入れた値のせいで「無制限」になってしまうのを防ぐ。無制限にするのは、はっきり 0 と書いたときだけ）。
    """
    override = household.get("monthly_image_limit")
    if override is None or isinstance(override, bool):
        return None
    # 0.5 や -0.5 のような小数は、切り捨てると 0（無制限）になってしまう。
    if isinstance(override, float) and not override.is_integer():
        return None
    try:
        value = int(override)
    except (TypeError, ValueError, OverflowError):
        return None
    return value if value >= 0 else None


def _quota_used(usage: Dict[str, Any]) -> int:
    """その月にAIで読み取った枚数。

    quota_images がまだない月（以前の版が記録した月と、切り替えた月の最初の読み取りまで）は、
    解析の記録の枚数（images）を使う。以前の版は images だけを記録していた。
    """
    value = usage.get(QUOTA_FIELD) if QUOTA_FIELD in usage else usage.get("images")
    return max(0, _as_int(value))


def analysis_quota_status(household: Dict[str, Any], usage: Dict[str, Any]) -> Optional[Dict[str, int]]:
    """その月に読み取った枚数と上限。上限がなければ None。"""
    if int(settings.MONTHLY_ANALYSIS_IMAGE_LIMIT) <= 0:
        return None
    limit = monthly_image_limit(household)
    if not limit:
        return None
    used = _quota_used(usage)
    return {"limit": limit, "used": used, "remaining": max(0, limit - used)}


def _run_in_transaction(client: firestore.Client, work: Any) -> Any:
    @firestore.transactional
    def apply(transaction: Any) -> Any:
        return work(transaction)

    return apply(client.transaction())


def reserve_analysis_images(household_id: str, requested_images: int = 1) -> Optional[Dict[str, Any]]:
    """読み取る前に、今月の枚数の枠を確保する。枠が足りなければ AnalysisQuotaExceeded。

    確認と加算を1つのトランザクションで行うので、同時に届いたリクエストが上限をすり抜けることはない。
    全体の設定（MONTHLY_ANALYSIS_IMAGE_LIMIT）が0のときは、この仕組み自体を使わない。
    """
    if int(settings.MONTHLY_ANALYSIS_IMAGE_LIMIT) <= 0:
        return None
    requested = max(1, int(requested_images))
    try:
        client = _firestore_client()
        household_ref = client.collection(HOUSEHOLDS).document(household_id)
        period = current_period()
        period_ref = _period_ref(client, household_id, period)

        def work(transaction: Any) -> Dict[str, Any]:
            household = household_ref.get(transaction=transaction).to_dict() or {}
            usage = period_ref.get(transaction=transaction).to_dict() or {}
            limit = monthly_image_limit(household)
            used = _quota_used(usage)
            if limit and used + requested > limit:
                raise AnalysisQuotaExceeded(limit, used, requested)
            transaction.set(period_ref, {
                "period": period,
                QUOTA_FIELD: used + requested,
                "updated_at": firestore.SERVER_TIMESTAMP,
            }, merge=True)
            return {"reserved": requested, "limit": limit, "used": used + requested, "period": period}

        return _run_in_transaction(client, work)
    except AnalysisQuotaExceeded:
        raise
    except Exception as exc:
        raise BillingStorageError("今月の利用状況を確認できませんでした。少し待ってからもう一度お試しください。") from exc


def release_analysis_images(household_id: str, count: int, period: str = "") -> None:
    """確保した枠のうち、AIを使わずに終わった分（読めなかった画像など）を戻す。"""
    unused = max(0, int(count))
    if not unused:
        return
    try:
        client = _firestore_client()
        _period_ref(client, household_id, period or current_period()).set({
            QUOTA_FIELD: firestore.Increment(-unused),
            "updated_at": firestore.SERVER_TIMESTAMP,
        }, merge=True)
    except Exception as exc:
        raise BillingStorageError("読み取り枚数の記録を更新できませんでした。") from exc


def assert_analysis_allowed(household_id: str, requested_images: int = 1) -> Optional[Dict[str, Any]]:
    """読み取りを始めてよいか確かめ、今月の枚数の枠を確保して返す。

    止める理由は、1か月に読み取れる枚数の上限だけ（MONTHLY_ANALYSIS_IMAGE_LIMIT が1以上のとき）。
    金額による利用の停止（未精算残高の上限）は廃止した。
    """
    return reserve_analysis_images(household_id, requested_images)


def record_ai_usage(
    household_id: str,
    usage: Dict[str, Any],
    *,
    stored_size_bytes: int = 0,
    receipts_detected: int = 0,
    success: bool = True,
) -> bool:
    if not settings.BILLING_ENABLED:
        return False
    client = _firestore_client()
    _load_or_initialize_storage_state(client, household_id)
    period = current_period()
    request_id = str(usage.get("request_id") or uuid.uuid4().hex)
    event_id = hashlib.sha256(f"{household_id}:{request_id}".encode("utf-8")).hexdigest()
    event_ref = client.collection(HOUSEHOLDS).document(household_id).collection(USAGE_EVENTS).document(event_id)
    period_ref = _period_ref(client, household_id, period)
    state_ref = _state_ref(client, household_id)
    stored_bytes = max(0, int(stored_size_bytes))
    event = {
        "period": period,
        "request_id": request_id,
        "model": str(usage.get("model") or settings.DEFAULT_AI_MODEL),
        "prompt_tokens": max(0, _as_int(usage.get("prompt_tokens"))),
        "completion_tokens": max(0, _as_int(usage.get("completion_tokens"))),
        "reasoning_tokens": max(0, _as_int(usage.get("reasoning_tokens"))),
        "total_tokens": max(0, _as_int(usage.get("total_tokens"))),
        "cost_usd": max(0.0, _as_number(usage.get("cost_usd"))),
        "duration_ms": max(0, _as_int(usage.get("duration_ms"))),
        "stored_size_bytes": stored_bytes,
        "receipts_detected": max(0, int(receipts_detected)),
        "success": bool(success),
        "created_at": firestore.SERVER_TIMESTAMP,
    }
    increments = {
        "period": period,
        "ai_requests": firestore.Increment(1),
        "ai_failed_requests": firestore.Increment(0 if success else 1),
        "prompt_tokens": firestore.Increment(event["prompt_tokens"]),
        "completion_tokens": firestore.Increment(event["completion_tokens"]),
        "reasoning_tokens": firestore.Increment(event["reasoning_tokens"]),
        "total_tokens": firestore.Increment(event["total_tokens"]),
        "ai_cost_usd": firestore.Increment(event["cost_usd"]),
        "cloud_run_ms": firestore.Increment(event["duration_ms"]),
        "api_requests": firestore.Increment(1),
        "images": firestore.Increment(1),
        # 読み取り枚数の欄がまだない月にも、0として作っておく（すでにあれば変わらない）。この版が記録した月を
        # 「以前の版が記録した月」と取り違えて images から数え始めると、月末に確保して月が変わってから記録した写真を、
        # 次の月にも数えてしまう。
        QUOTA_FIELD: firestore.Increment(0),
        "receipts_detected": firestore.Increment(event["receipts_detected"]),
        "gcs_uploads": firestore.Increment(1 if stored_bytes else 0),
        "storage_bytes_added": firestore.Increment(stored_bytes),
        "firestore_writes_estimate": firestore.Increment(3),
        "updated_at": firestore.SERVER_TIMESTAMP,
    }

    @firestore.transactional
    def apply(transaction: Any) -> bool:
        if event_ref.get(transaction=transaction).exists:
            return False
        transaction.set(event_ref, event)
        transaction.set(period_ref, increments, merge=True)
        transaction.set(state_ref, {
            "storage_bytes_current": firestore.Increment(stored_bytes),
            "updated_at": firestore.SERVER_TIMESTAMP,
        }, merge=True)
        return True

    try:
        return bool(apply(client.transaction()))
    except Exception as exc:
        raise BillingStorageError("AI利用料金を記録できませんでした。") from exc


def _activity_increments(period: str, entry: Dict[str, float]) -> Dict[str, Any]:
    return {
        "period": period,
        "cloud_run_ms": firestore.Increment(int(entry.get("cloud_run_ms", 0))),
        "api_requests": firestore.Increment(int(entry.get("api_requests", 0))),
        "firestore_reads_estimate": firestore.Increment(int(entry.get("firestore_reads_estimate", 0))),
        # +1 は、この利用量の保存そのものの書き込み。
        "firestore_writes_estimate": firestore.Increment(int(entry.get("firestore_writes_estimate", 0)) + 1),
        "firestore_deletes_estimate": firestore.Increment(int(entry.get("firestore_deletes_estimate", 0))),
        "gcs_downloads": firestore.Increment(int(entry.get("gcs_downloads", 0))),
        "gcs_download_bytes": firestore.Increment(int(entry.get("gcs_download_bytes", 0))),
        "storage_bytes_deleted": firestore.Increment(int(entry.get("storage_bytes_deleted", 0))),
        "updated_at": firestore.SERVER_TIMESTAMP,
    }


def _restore_activity(entries: List[Tuple[Tuple[str, str], Dict[str, float]]]) -> None:
    """Put entries back after a failed write so the usage is not lost."""
    with _activity_lock:
        for key, entry in entries:
            current = _activity_buffer.get(key)
            if current is None:
                _activity_buffer[key] = entry
                continue
            for field in ACTIVITY_FIELDS:
                current[field] = current.get(field, 0) + entry.get(field, 0)
            current["events"] = current.get("events", 0) + entry.get("events", 0)
            current["first_at"] = min(current.get("first_at", entry["first_at"]), entry["first_at"])


def _write_activity(
    client: firestore.Client,
    entries: List[Tuple[Tuple[str, str], Dict[str, float]]],
    *,
    state_update: Optional[Tuple[str, int]] = None,
) -> None:
    if not entries and state_update is None:
        return
    try:
        for start in range(0, max(1, len(entries)), 400):
            batch = client.batch()
            for (household_id, period), entry in entries[start:start + 400]:
                batch.set(_period_ref(client, household_id, period), _activity_increments(period, entry), merge=True)
            if state_update is not None and start == 0:
                state_household_id, delta = state_update
                batch.set(_state_ref(client, state_household_id), {
                    "storage_bytes_current": firestore.Increment(int(delta)),
                    "updated_at": firestore.SERVER_TIMESTAMP,
                }, merge=True)
            batch.commit()
    except Exception as exc:
        _restore_activity(entries)
        raise BillingStorageError("Cloud利用量を記録できませんでした。") from exc


def record_cloud_activity(
    household_id: str,
    *,
    duration_ms: int = 0,
    firestore_reads: int = 0,
    firestore_writes: int = 0,
    firestore_deletes: int = 0,
    gcs_downloads: int = 0,
    gcs_download_bytes: int = 0,
    storage_bytes_delta: int = 0,
) -> None:
    """Add the usage of one request to the running total of the household for the month.

    The totals are kept in memory and written together: after
    ``ACTIVITY_FLUSH_MAX_EVENTS`` requests or ``ACTIVITY_FLUSH_INTERVAL_SECONDS``,
    whichever comes first, and when the server shuts down.
    """
    if not settings.BILLING_ENABLED or not household_id:
        return
    period = current_period()
    key = (household_id, period)
    now = time.monotonic()
    due: List[Tuple[Tuple[str, str], Dict[str, float]]] = []
    with _activity_lock:
        entry = _activity_buffer.get(key)
        if entry is None:
            entry = {"first_at": now, "events": 0}
            _activity_buffer[key] = entry
        entry["events"] = entry.get("events", 0) + 1
        additions = {
            "cloud_run_ms": max(0, int(duration_ms)),
            "api_requests": 1,
            "firestore_reads_estimate": max(0, int(firestore_reads)),
            "firestore_writes_estimate": max(0, int(firestore_writes)),
            "firestore_deletes_estimate": max(0, int(firestore_deletes)),
            "gcs_downloads": max(0, int(gcs_downloads)),
            "gcs_download_bytes": max(0, int(gcs_download_bytes)),
            "storage_bytes_deleted": max(0, -int(storage_bytes_delta)),
        }
        for field, amount in additions.items():
            entry[field] = entry.get(field, 0) + amount

        # 画像の保存量が変わるときは、家計簿の現在の保存量も更新するのですぐに書く。
        write_own_now = (
            bool(storage_bytes_delta)
            or entry["events"] >= ACTIVITY_FLUSH_MAX_EVENTS
            or now - entry["first_at"] >= ACTIVITY_FLUSH_INTERVAL_SECONDS
        )
        if write_own_now:
            due.append((key, _activity_buffer.pop(key)))
        # ついでに、しばらく動きのないほかの家計簿の保存待ちも少しだけ書き出す。
        swept = 0
        for other_key in list(_activity_buffer.keys()):
            if swept >= ACTIVITY_SWEEP_LIMIT:
                break
            other = _activity_buffer[other_key]
            if now - other["first_at"] < ACTIVITY_FLUSH_INTERVAL_SECONDS:
                break
            due.append((other_key, _activity_buffer.pop(other_key)))
            swept += 1

    if not due:
        return
    client = _firestore_client()
    state_update: Optional[Tuple[str, int]] = None
    if storage_bytes_delta:
        try:
            _, state_initialized_now = _load_or_initialize_storage_state(client, household_id)
        except Exception as exc:
            _restore_activity(due)
            raise BillingStorageError("Cloud利用量を記録できませんでした。") from exc
        # 初期化したばかりなら、現在の記録から数え直した値がすでに入っている。
        if not state_initialized_now:
            state_update = (household_id, int(storage_bytes_delta))
    _write_activity(client, due, state_update=state_update)


def flush_cloud_activity(household_id: str = "") -> int:
    """Write buffered usage now: for one household, or everything (used on shutdown)."""
    with _activity_lock:
        keys = [key for key in _activity_buffer if not household_id or key[0] == household_id]
        due = [(key, _activity_buffer.pop(key)) for key in keys]
    if not due:
        return 0
    _write_activity(_firestore_client(), due)
    return len(due)


def pending_cloud_activity() -> int:
    with _activity_lock:
        return len(_activity_buffer)


def clear_cloud_activity_buffer() -> None:
    with _activity_lock:
        _activity_buffer.clear()


def set_household_image_limit(
    household_id: str,
    monthly_image_limit: Optional[int],
    *,
    admin: Any = None,
) -> Dict[str, Any]:
    """管理者が、家計簿ごとの「1か月にAIで読み取れる枚数」を変える。

    ``monthly_image_limit`` が None のときは家計簿ごとの設定を消し、全体の設定（MONTHLY_ANALYSIS_IMAGE_LIMIT）に戻す。
    だれがいつ変えたかを、家計簿の文書に残す。
    """
    if monthly_image_limit is not None:
        monthly_image_limit = int(monthly_image_limit)
        if monthly_image_limit < 1:
            raise ValueError("読み取り上限は1枚以上で指定してください。")
    household_ref = _firestore_client().collection(HOUSEHOLDS).document(household_id)
    try:
        # update は、文書がないときは失敗する（存在しない家計簿の文書を作ってしまわない）。
        household_ref.update({
            "monthly_image_limit": firestore.DELETE_FIELD if monthly_image_limit is None else monthly_image_limit,
            "image_limit_updated_at": firestore.SERVER_TIMESTAMP,
            "image_limit_updated_by": {
                "subject": str(getattr(admin, "subject", "") or ""),
                "email": str(getattr(admin, "email", "") or ""),
            },
        })
    except NotFound as exc:
        raise HouseholdNotFound("家計簿が見つかりません。") from exc
    except Exception as exc:
        raise BillingStorageError("読み取り上限を保存できませんでした。") from exc
    try:
        return get_household_summary(household_id)
    except HouseholdNotFound:
        raise
    except BillingStorageError:
        # 上限はもう保存できている。直後の利用状況の読み取りだけが失敗したときに「保存できなかった」と
        # 返すと、管理者が結果を取り違える。保存した上限だけを返す（画面は保存のあとで一覧を読み直す）。
        return {
            "period": current_period(),
            "household": {"id": household_id},
            "image_limit": {
                "default": max(0, int(settings.MONTHLY_ANALYSIS_IMAGE_LIMIT)),
                "household": monthly_image_limit,
            },
        }


def list_household_summaries(period: str = "") -> Dict[str, Any]:
    period = normalize_period(period)
    image_limit_default = max(0, int(settings.MONTHLY_ANALYSIS_IMAGE_LIMIT))
    if not settings.BILLING_ENABLED:
        return {
            "period": period,
            "households": [],
            "total_estimated_cost_jpy": 0,
            "image_limit_default": image_limit_default,
        }
    client = _firestore_client()
    # 家計簿の基本情報は、一覧の読み取り結果を使い回す（家計簿ごとに読み直さない）。
    try:
        snapshots = list(client.collection(HOUSEHOLDS).stream())
    except Exception as exc:
        logger.warning("Household list could not be read for the usage list", exc_info=True)
        raise BillingStorageError(SUMMARY_READ_ERROR) from exc

    def summarize(snapshot: Any) -> Dict[str, Any]:
        return get_household_summary(snapshot.id, period, household=snapshot.to_dict() or {})

    # 1件ずつ順番に読むと、家計簿が増えたときに一覧の表示が分単位でかかる。数件ずつ同時に読む。
    with ThreadPoolExecutor(max_workers=ADMIN_SUMMARY_WORKERS) as pool:
        summaries = list(pool.map(summarize, snapshots))
    # 費用のかかっている家計簿を上に並べる。
    summaries.sort(key=lambda item: item["costs"]["estimated_cost_jpy"], reverse=True)
    return {
        "period": period,
        "households": summaries,
        "total_estimated_cost_jpy": round(sum(item["costs"]["estimated_cost_jpy"] for item in summaries), 2),
        # 全体の設定（標準の枚数）。0 は、読み取り枚数の上限そのものを使っていない。
        "image_limit_default": image_limit_default,
    }
