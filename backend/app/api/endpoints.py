import asyncio
import logging
import math
import time
from datetime import datetime, timedelta, timezone
from typing import Any, List, Optional

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request, UploadFile
from fastapi.responses import Response
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.formparsers import MultiPartException
from starlette.requests import ClientDisconnect

from app.auth import AuthenticatedUser, require_authorized_user, require_session_user
from app.config import settings
from app.models import (
    CategoryReassign,
    HouseholdImageLimitAdminUpdate,
    HouseholdInviteCreate,
    HouseholdSettingsWrite,
    ItemMasterUpdate,
    ReceiptWrite,
)
from app.services.ai_service import ReceiptAnalysisError, analyze_receipt_image
from app.services.billing_service import (
    AnalysisQuotaExceeded,
    BillingStorageError,
    HouseholdNotFound,
    assert_analysis_allowed,
    get_household_summary,
    list_household_summaries,
    record_ai_usage,
    record_cloud_activity,
    release_analysis_images,
    set_household_image_limit,
)
from app.services.household_settings import (
    SettingsNotFoundError,
    category_names,
    get_household_settings,
    reassign_category,
    save_household_settings,
)
from app.services.image_storage import (
    ImageInputError,
    ImageStorageError,
    compress_receipt_image,
    create_receipt_thumbnail,
    download_receipt_image,
    get_cached_thumbnail,
    put_cached_thumbnail,
    upload_receipt_image,
    validate_household_image,
)
from app.services.rate_limit import SlidingWindowLimiter
from app.services.shared_storage import (
    InvalidReceiptError,
    ReceiptNotFoundError,
    SharedStorageError,
    create_receipt,
    delete_receipt,
    get_receipt,
    list_receipt_changes,
    list_receipts,
    new_sync_cursor,
    parse_sync_cursor,
    update_item_master,
    update_receipt,
)
from app.services.tenant_service import (
    TenantStorageError,
    accept_invitation,
    approve_signup,
    ban_user,
    cancel_invitation,
    decline_invitation,
    invite_household_member,
    leave_household,
    list_household_members,
    list_incoming_invitations,
    list_platform_users,
    list_signup_requests,
    remove_household_member,
    require_household_owner,
    require_platform_admin,
    unban_user,
)

logger = logging.getLogger(__name__)
router = APIRouter()
MAX_IMAGES_PER_REQUEST = 10
# 1枚ずつ順番に待つと10枚で1分以上かかるため、AI解析は数枚ずつ並行して進める。
ANALYSIS_CONCURRENCY = 3
# 「全件の読み込み」は記録の件数だけ読み取りが発生する。同じ人が短い時間に繰り返せる量に上限をつけ、
# 画面側の不具合や連打で費用が膨らむのを止める。
full_sync_limiter = SlidingWindowLimiter(
    settings.FULL_SYNC_LIMIT_COUNT,
    settings.FULL_SYNC_LIMIT_WINDOW_SECONDS,
)
# これより前からの「変わった分」は、ほぼ全件の読み込みと同じ重さになりうるので、全件の読み込みと同じ1回分として数える
# （古い起点を送り続ければ回数制限なしで大量に読める、という抜け道をなくす）。
HEAVY_SYNC_AGE = timedelta(days=1)
# 起点が新しい「変わった分」は、返した記録の件数に応じて数える。この件数で1回分（それ以上は何件でも1回分）。
# ふだんの同期は数件しか返さないので、回数をほとんど使わない。一括変更の直後などに大量の記録を何度も読み直すと、
# 全件の読み込みと同じように止まる（1回の返事が小さくても、合計の件数で数えるので抜け道にならない）。
DELTA_RECORDS_PER_HEAVY_READ = 200
# 「品名の一括変更」「カテゴリの付け替え」は、全件を読んで該当分を書き換える。同じ人が繰り返せる量に上限をつける。
bulk_edit_limiter = SlidingWindowLimiter(
    settings.BULK_EDIT_LIMIT_COUNT,
    settings.BULK_EDIT_LIMIT_WINDOW_SECONDS,
)
# まとめての変更は、読んだ記録の件数に応じて数える。この件数で1回分（それ以上は何件でも1回分）。
# 記録の少ない家計簿で、品名を1件ずつ直していく、ふつうの整理が止まらないようにする。
BULK_EDIT_RECORDS_PER_HIT = 500
# 記録がほとんどない家計簿でも、1回の変更をこれより軽くは数えない（呼び出しの回数そのものにも上限をつける）。
BULK_EDIT_MIN_WEIGHT = 0.1
HEAVY_READ_REFUSED = "記録の読み込みが続いたため、少し時間をおいています。"
BULK_EDIT_REFUSED = "まとめての変更が続いたため、少し時間をおいています。"


def _limiter_key(user: AuthenticatedUser) -> str:
    return f"{user.household_id}:{user.subject}"


def _too_many_requests(detail: str, retry_after: int) -> HTTPException:
    # 「少し」がどのくらいかを伝える（長いときは、制限の時間いっぱい待つことがある）。
    minutes = max(1, math.ceil(retry_after / 60))
    return HTTPException(
        status_code=429,
        detail=f"{detail}約{minutes}分後にもう一度お試しください。",
        headers={"Retry-After": str(retry_after)},
    )


def _full_sync_limit_applies() -> bool:
    # ログインを使わない手元での確認では、全員が同じ利用者として扱われるので制限しない。
    return bool(settings.AUTH_REQUIRED) and full_sync_limiter.enabled


def _check_full_sync_allowed(user: AuthenticatedUser) -> None:
    """重い読み込み（全件、または古い起点からの読み込み）を1回分数える。回数を使い切っていたら断る。"""
    if not _full_sync_limit_applies():
        return
    retry_after = full_sync_limiter.check(_limiter_key(user))
    if retry_after:
        raise _too_many_requests(HEAVY_READ_REFUSED, retry_after)


def _reserve_delta_read(user: AuthenticatedUser) -> Optional[List[float]]:
    """起点の新しい「変わった分」を読む前に、重い読み込み1回分を確保する。回数を使い切っていたら断る。

    読む前に確保するので、同時に届いた依頼が上限をすり抜けない。読み終えたら ``_settle_delta_read`` で、
    返した件数に応じた重さに直す。
    """
    if not _full_sync_limit_applies():
        return None
    retry_after, entry = full_sync_limiter.reserve(_limiter_key(user))
    if retry_after:
        raise _too_many_requests(HEAVY_READ_REFUSED, retry_after)
    return entry


def _settle_delta_read(user: AuthenticatedUser, entry: Optional[List[float]], records: int) -> None:
    """確保した1回分を、返した記録の件数に応じた重さに直す（0件なら、使わなかったことにする）。"""
    if entry is not None:
        weight = min(1.0, max(0, records) / DELTA_RECORDS_PER_HEAVY_READ)
        full_sync_limiter.settle(_limiter_key(user), entry, weight)


def _bulk_edit_limit_applies() -> bool:
    # ログインを使わない手元での確認では、全員が同じ利用者として扱われるので制限しない。
    return bool(settings.AUTH_REQUIRED) and bulk_edit_limiter.enabled


def _reserve_bulk_edit(user: AuthenticatedUser) -> Optional[List[float]]:
    """まとめての変更を始める前に、1回分を確保する。使い切っていたら、待ち時間の目安を添えて断る。"""
    if not _bulk_edit_limit_applies():
        return None
    retry_after, entry = bulk_edit_limiter.reserve(_limiter_key(user))
    if retry_after:
        raise _too_many_requests(BULK_EDIT_REFUSED, retry_after)
    return entry


def _settle_bulk_edit(user: AuthenticatedUser, entry: Optional[List[float]], scanned: int) -> None:
    """確保した1回分を、実際に読んだ記録の件数に応じた重さに直す（失敗したときは直さず、1回分のままにする）。"""
    if entry is not None:
        weight = min(1.0, max(BULK_EDIT_MIN_WEIGHT, max(0, scanned) / BULK_EDIT_RECORDS_PER_HIT))
        bulk_edit_limiter.settle(_limiter_key(user), entry, weight)


# 利用量の記録に失敗しても、利用者の操作そのものは失敗させない。
async def _record_activity_safely(household_id: str, **usage: int) -> None:
    try:
        await asyncio.to_thread(record_cloud_activity, household_id, **usage)
    except Exception:
        logger.warning("Cloud利用量を記録できませんでした。", exc_info=True)


async def _record_ai_usage_safely(household_id: str, usage: dict, **details: object) -> None:
    if not usage:
        return
    try:
        await asyncio.to_thread(
            record_ai_usage,
            household_id,
            usage,
            **details,
        )
    except Exception:
        logger.warning("AI利用料金を記録できませんでした。", exc_info=True)


def _elapsed_ms(started_at: float) -> int:
    return max(0, int((time.perf_counter() - started_at) * 1000))


async def _analyze_one_image(
    upload: UploadFile,
    user: AuthenticatedUser,
    categories: List[str],
    semaphore: asyncio.Semaphore,
) -> dict:
    """1枚分の解析。失敗しても他の画像の結果は返せるよう、エラーは結果に含めて返す。"""
    filename = upload.filename or "(ファイル名なし)"
    async with semaphore:
        usage: dict = {}
        try:
            # 大きすぎるファイルは、メモリへ読み込む前に断る。
            declared_size = getattr(upload, "size", None)
            if isinstance(declared_size, int) and declared_size > settings.RECEIPT_IMAGE_MAX_UPLOAD_BYTES:
                raise ImageInputError(
                    f"画像サイズが上限（{settings.RECEIPT_IMAGE_MAX_UPLOAD_BYTES // 1000000}MB）を超えています。"
                )
            image_bytes = await upload.read()
            original_size_bytes = len(image_bytes)
            compressed_bytes, compressed_content_type = await asyncio.to_thread(compress_receipt_image, image_bytes)
            result = await analyze_receipt_image(
                compressed_bytes,
                content_type=compressed_content_type,
                household_id=user.household_id,
                categories=categories,
            )
            usage = result.get("_usage", {})
            image_receipts = result.get("receipts", [])
            # レシートが写っていない画像は、どの記録からも参照されないので保存しない。
            stored_image = None
            if image_receipts:
                stored_image = await asyncio.to_thread(upload_receipt_image, compressed_bytes, user.household_id)
            for receipt in image_receipts:
                receipt["source_filename"] = filename
                if stored_image:
                    receipt["image_storage"] = stored_image
            await _record_ai_usage_safely(
                user.household_id,
                usage,
                stored_size_bytes=int((stored_image or {}).get("size_bytes") or 0),
                receipts_detected=len(image_receipts),
                success=True,
            )
            return {
                "filename": upload.filename,
                "receipts": image_receipts,
                "image_storage": stored_image,
                "original_size_bytes": original_size_bytes,
                "stored_size_bytes": len(compressed_bytes),
                "ai_used": True,
            }
        except ImageInputError as exc:
            return {"filename": upload.filename, "receipts": [], "error": str(exc), "status": 400, "ai_used": False}
        except ImageStorageError as exc:
            await _record_ai_usage_safely(user.household_id, usage, success=False)
            logger.warning("レシート画像の保存に失敗しました: %s", exc)
            return {"filename": upload.filename, "receipts": [], "error": str(exc), "status": 503, "ai_used": bool(usage)}
        except ReceiptAnalysisError as exc:
            await _record_ai_usage_safely(user.household_id, exc.usage, success=False)
            logger.warning("レシート画像解析を完了できませんでした: %s", exc)
            return {
                "filename": upload.filename,
                "receipts": [],
                "error": str(exc),
                "status": 502,
                # 費用がかかった（かもしれない）依頼は、読み取り枠を戻さない。
                "ai_used": bool(exc.usage) or bool(getattr(exc, "ai_may_have_run", False)),
            }
        except Exception:
            logger.error("レシート画像解析エラー", exc_info=True)
            return {
                "filename": upload.filename,
                "receipts": [],
                "error": "レシート画像解析中に予期しないエラーが発生しました。",
                "status": 500,
                "ai_used": bool(usage),
            }


# 応答には含めない、処理用の目印。
_INTERNAL_IMAGE_KEYS = ("status", "ai_used")


async def _read_upload_form(
    request: Request,
    *,
    max_bytes: int,
    max_files: int,
    too_large_detail: str,
    invalid_detail: str,
) -> Any:
    """送られたファイルを受け取る。必ず、ログインと権限を確かめた後に呼ぶ。

    エンドポイントの引数にファイルを書くと、確認より先に全体が読み込まれてしまう。ここで自分で受け取ることで、
    ログインしていない相手の送信は読み込まずに断れる。全体の大きさが上限を超えたら、その時点で受け取りをやめる
    （大きさを申告しない送り方でも止められる）。呼び出し側は、使い終わったら close() すること。
    """
    declared = request.headers.get("content-length", "")
    too_large = max_bytes > 0 and declared.isdigit() and int(declared) > max_bytes
    received = 0

    async def limited_receive() -> Any:
        nonlocal received, too_large
        message = await request.receive()
        if max_bytes > 0 and message.get("type") == "http.request":
            received += len(message.get("body") or b"")
            if received > max_bytes:
                too_large = True
                # 受け取り途中の一時ファイルを片付けてもらうため、フォームの読み取りエラーとして知らせる。
                raise MultiPartException("request body is too large")
        return message

    if not too_large:
        try:
            return await Request(request.scope, limited_receive).form(max_files=max_files, max_fields=max_files + 4)
        except (StarletteHTTPException, MultiPartException, ValueError, ClientDisconnect) as exc:
            # ValueError は、送信の形式が壊れているときに読み取り部品が出すエラー。
            # ClientDisconnect は、送信の途中で相手との接続が切れたとき。
            if not too_large:
                # 枚数が多すぎる、送信の形式が壊れている、または送信が途中で切れた（どれもサーバーの故障ではない）。
                raise HTTPException(status_code=400, detail=invalid_detail) from exc
    raise HTTPException(status_code=413, detail=too_large_detail)


def _is_uploaded_file(value: Any) -> bool:
    return hasattr(value, "filename") and hasattr(value, "read")


async def _release_unused_quota(household_id: str, reservation: Any, unused: int) -> int:
    """確保した今月の枚数のうち、AIを使わずに終わった分（読めなかった画像など）を戻す。戻した枚数を返す。"""
    if not isinstance(reservation, dict) or not reservation.get("reserved"):
        return 0
    count = min(int(unused), int(reservation["reserved"]))
    if count <= 0:
        return 0
    try:
        await asyncio.to_thread(
            release_analysis_images,
            household_id,
            count,
            str(reservation.get("period") or ""),
        )
        return count
    except Exception:
        logger.warning("使わなかった読み取り枠を戻せませんでした。", exc_info=True)
        return 0


def _quota_for_response(reservation: Any, released: int) -> Optional[dict]:
    """今月の読み取り枚数の状況（上限がないときは None）。画面で「残り何枚」を知らせるために返す。"""
    if not isinstance(reservation, dict) or not int(reservation.get("limit") or 0):
        return None
    limit = int(reservation["limit"])
    used = max(0, int(reservation.get("used") or 0) - released)
    return {"limit": limit, "used": used, "remaining": max(0, limit - used)}


@router.post("/receipts/analyze")
async def analyze_receipts(
    request: Request,
    user: AuthenticatedUser = Depends(require_authorized_user),
):
    """画像ごとにAI解析し、選択中の家計簿領域へ画像を保存します。

    一部の画像だけ失敗した場合は、成功した画像の結果と失敗理由をまとめて返します。

    送られた画像は、ログインと権限を確かめてから読み込みます。
    """
    form = await _read_upload_form(
        request,
        max_bytes=int(settings.ANALYZE_MAX_REQUEST_BYTES),
        # 枚数の上限を1枚だけ超える送信までは受け取り、下で分かりやすい説明を返す。
        max_files=MAX_IMAGES_PER_REQUEST + 1,
        too_large_detail="送るデータが大きすぎます。画像の枚数を減らしてもう一度お試しください。",
        invalid_detail=f"画像を受け取れませんでした。一度にアップロードできる画像は{MAX_IMAGES_PER_REQUEST}枚までです。",
    )
    try:
        uploaded_files = [
            value
            for key, value in form.multi_items()
            if key in ("files", "file") and _is_uploaded_file(value)
        ]
        return await _analyze_uploaded_files(uploaded_files, user)
    finally:
        await form.close()


async def _analyze_uploaded_files(uploaded_files: List[Any], user: AuthenticatedUser) -> dict:
    if not uploaded_files:
        raise HTTPException(status_code=400, detail="画像ファイルを1枚以上アップロードしてください。")
    if len(uploaded_files) > MAX_IMAGES_PER_REQUEST:
        raise HTTPException(status_code=400, detail=f"一度にアップロードできる画像は{MAX_IMAGES_PER_REQUEST}枚までです。")
    invalid_files = [
        upload.filename or "(ファイル名なし)"
        for upload in uploaded_files
        if not (upload.content_type or "").startswith("image/")
    ]
    if invalid_files:
        raise HTTPException(status_code=400, detail=f"画像ファイルのみアップロードできます: {', '.join(invalid_files)}")

    try:
        reservation = await asyncio.to_thread(assert_analysis_allowed, user.household_id, len(uploaded_files))
    except AnalysisQuotaExceeded as exc:
        raise HTTPException(status_code=429, detail=str(exc)) from exc
    except BillingStorageError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc

    images: Optional[List[dict]] = None
    analysis_started = False
    released = 0
    try:
        categories = await asyncio.to_thread(category_names, user.household_id)
        semaphore = asyncio.Semaphore(ANALYSIS_CONCURRENCY)
        analysis_started = True
        images = list(await asyncio.gather(*(
            _analyze_one_image(upload, user, categories, semaphore) for upload in uploaded_files
        )))
    finally:
        if images is not None:
            # AIを使わずに終わった分（読めなかった画像など）の枠を戻す。
            unused = sum(1 for image in images if not image.get("ai_used"))
            released = await _release_unused_quota(user.household_id, reservation, unused)
        elif not analysis_started:
            # 読み取りを始める前に失敗した。確保した分をすべて戻す。
            await _release_unused_quota(user.household_id, reservation, len(uploaded_files))
        # 読み取りの途中で打ち切られたときは、どこまでAIを使ったか分からないので戻さない（費用の上限を優先する）。
    failures = [image for image in images if image.get("error")]
    if len(failures) == len(images):
        first = failures[0]
        # 理由ごとに「何枚目か」をまとめる（全部失敗しているので、番号は送られた写真の順番と同じ）。
        reasons: dict = {}
        for number, image in enumerate(failures, start=1):
            reasons.setdefault(image["error"], []).append(str(number))
        if len(reasons) == 1:
            raise HTTPException(status_code=first["status"], detail=first["error"])
        # 写真によって理由が違うときに最初の1枚の理由だけを返すと、ほかの写真の理由（AIに送ったあとの時間切れで
        # 今月の枚数に数えた、など）が伝わらない。すべての理由を並べ、状態コードはいちばん重いものにする。
        raise HTTPException(
            status_code=max(image["status"] for image in failures),
            detail=" ".join(f"{'・'.join(numbers)}枚目: {reason}" for reason, numbers in reasons.items()),
        )

    receipts = [receipt for image in images for receipt in image["receipts"]]
    return {
        "success": True,
        "images": [{key: value for key, value in image.items() if key not in _INTERNAL_IMAGE_KEYS} for image in images],
        "receipts": receipts,
        "total_images": len(images),
        "total_receipts": len(receipts),
        "failed_images": len(failures),
        "data": receipts[0] if len(receipts) == 1 else None,
        "analysis_quota": _quota_for_response(reservation, released),
    }


@router.get("/receipts")
async def get_shared_receipts(
    since: str = Query(default="", max_length=64),
    x_sync_since: str = Header(default="", alias="X-Sync-Since", max_length=64),
    user: AuthenticatedUser = Depends(require_authorized_user),
):
    """家計簿の記録を返します。

    前回の応答の ``cursor`` を ``X-Sync-Since`` ヘッダー（または ``since``）で送ると、それ以降に変わった記録と
    消えた記録のIDだけを返します（``mode`` が ``delta``）。送らない場合や古すぎる場合は全件を返します
    （``mode`` が ``full``）。端末は ``mode`` を見て、差し替えるか継ぎ足すかを決めます。

    起点をURLではなくヘッダーで受けるのは、URLを毎回同じにして、ブラウザーが行う事前確認（プリフライト）の
    結果を使い回せるようにするため（同期のたびに通信が1往復増えるのを防ぐ）。
    """
    started_at = time.perf_counter()
    # 読み始める前の時刻を次回の起点にする（読み込み中の書き込みを次回に必ず拾うため）。
    cursor = new_sync_cursor()
    since_at = parse_sync_cursor(x_sync_since or since)
    try:
        if since_at is not None:
            recent = datetime.now(timezone.utc) - since_at <= HEAVY_SYNC_AGE
            reservation = None
            if recent:
                reservation = _reserve_delta_read(user)
            else:
                _check_full_sync_allowed(user)
            try:
                changes = await asyncio.to_thread(list_receipt_changes, user.household_id, since_at)
            except BaseException:
                # 読めなかったときは、確保した分を使わなかったことにする。
                _settle_delta_read(user, reservation, 0)
                raise
            changed = changes["receipts"]
            deleted_ids = changes["deleted_ids"]
            _settle_delta_read(user, reservation, len(changed) + len(deleted_ids))
            # 結果が0件の問い合わせも1回の読み取りとして数えられる。
            reads = max(1, len(changed)) + max(1, len(deleted_ids))
            await _record_activity_safely(user.household_id, duration_ms=_elapsed_ms(started_at), firestore_reads=reads)
            return {
                "success": True,
                "mode": "delta",
                "receipts": changed,
                "deleted_ids": deleted_ids,
                "count": len(changed),
                "cursor": cursor,
                "household_id": user.household_id,
            }
        _check_full_sync_allowed(user)
        receipts = await asyncio.to_thread(list_receipts, user.household_id)
        await _record_activity_safely(user.household_id, duration_ms=_elapsed_ms(started_at), firestore_reads=max(1, len(receipts)))
        return {
            "success": True,
            "mode": "full",
            "receipts": receipts,
            "count": len(receipts),
            "cursor": cursor,
            "household_id": user.household_id,
        }
    except SharedStorageError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc


@router.post("/receipts", status_code=201)
async def create_shared_receipt(payload: ReceiptWrite, user: AuthenticatedUser = Depends(require_authorized_user)):
    started_at = time.perf_counter()
    try:
        receipt = await asyncio.to_thread(create_receipt, user.household_id, payload, user)
        await _record_activity_safely(user.household_id, duration_ms=_elapsed_ms(started_at), firestore_reads=1, firestore_writes=1)
        return {"success": True, "receipt": receipt}
    except InvalidReceiptError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except SharedStorageError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc


@router.put("/receipts/{receipt_id}")
async def update_shared_receipt(receipt_id: str, payload: ReceiptWrite, user: AuthenticatedUser = Depends(require_authorized_user)):
    started_at = time.perf_counter()
    try:
        receipt = await asyncio.to_thread(update_receipt, user.household_id, receipt_id, payload, user)
        await _record_activity_safely(user.household_id, duration_ms=_elapsed_ms(started_at), firestore_reads=2, firestore_writes=1)
        return {"success": True, "receipt": receipt}
    except ReceiptNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except InvalidReceiptError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except SharedStorageError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc


@router.delete("/receipts/{receipt_id}")
async def delete_shared_receipt(receipt_id: str, user: AuthenticatedUser = Depends(require_authorized_user)):
    started_at = time.perf_counter()
    try:
        result = await asyncio.to_thread(delete_receipt, user.household_id, receipt_id)
        deleted_bytes = int((((result.get("receipt") or {}).get("image_storage") or {}).get("size_bytes")) or 0)
        await _record_activity_safely(user.household_id, duration_ms=_elapsed_ms(started_at), firestore_reads=2, firestore_writes=1, firestore_deletes=1, storage_bytes_delta=-deleted_bytes if result.get("image_deleted") else 0)
        return {"success": True, **result}
    except ReceiptNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except SharedStorageError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc


@router.get("/receipts/{receipt_id}/image")
async def get_shared_receipt_image(
    receipt_id: str,
    thumb: bool = Query(default=False),
    user: AuthenticatedUser = Depends(require_authorized_user),
):
    started_at = time.perf_counter()
    # ブラウザー自体のキャッシュには短い時間しか残させない（ログアウトしてもアプリから消せないため）。
    # 同じ写真を何度も送らないための長期の保存は、画面側がログアウト時に消せる場所へ自分で行う。
    full_cache = "private, max-age=600"
    thumb_cache = "private, max-age=3600"
    try:
        receipt = await asyncio.to_thread(get_receipt, user.household_id, receipt_id)
        image_storage = receipt.get("image_storage") or {}
        object_name = str(image_storage.get("object_name") or "")
        if not object_name:
            raise HTTPException(status_code=404, detail="このレシートには画像がありません。")
        validated_object = validate_household_image(object_name, user.household_id)
        if thumb:
            cached = get_cached_thumbnail(validated_object)
            if cached is not None:
                thumb_bytes, thumb_type = cached
                await _record_activity_safely(user.household_id, duration_ms=_elapsed_ms(started_at), firestore_reads=1)
                return Response(
                    content=thumb_bytes,
                    media_type=thumb_type,
                    headers={"Cache-Control": thumb_cache},
                )
            image_bytes, _ = await asyncio.to_thread(download_receipt_image, validated_object)
            thumb_bytes, thumb_type = await asyncio.to_thread(create_receipt_thumbnail, image_bytes)
            put_cached_thumbnail(validated_object, thumb_bytes, thumb_type)
            await _record_activity_safely(user.household_id, duration_ms=_elapsed_ms(started_at), firestore_reads=1, gcs_downloads=1, gcs_download_bytes=len(image_bytes))
            return Response(
                content=thumb_bytes,
                media_type=thumb_type,
                headers={"Cache-Control": thumb_cache},
            )
        image_bytes, content_type = await asyncio.to_thread(download_receipt_image, validated_object)
        await _record_activity_safely(user.household_id, duration_ms=_elapsed_ms(started_at), firestore_reads=1, gcs_downloads=1, gcs_download_bytes=len(image_bytes))
        return Response(
            content=image_bytes,
            media_type=content_type,
            headers={"Cache-Control": full_cache},
        )
    except HTTPException:
        raise
    except ReceiptNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ImageStorageError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except SharedStorageError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc


@router.patch("/items/master")
async def update_shared_item_master(payload: ItemMasterUpdate, user: AuthenticatedUser = Depends(require_authorized_user)):
    reservation = _reserve_bulk_edit(user)
    started_at = time.perf_counter()
    try:
        result = await asyncio.to_thread(update_item_master, user.household_id, payload, user)
        affected = int(result.get("affected_receipts") or 0)
        # 該当する記録がなくても、全件を読んでいる。実際に読んだ件数を利用量として記録する。
        scanned = int(result.get("scanned_receipts") or 0)
        _settle_bulk_edit(user, reservation, max(scanned, affected))
        await _record_activity_safely(user.household_id, duration_ms=_elapsed_ms(started_at), firestore_reads=max(1, scanned, affected), firestore_writes=affected)
        return {"success": True, "affected_receipts": affected}
    except SharedStorageError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc


@router.get("/household/settings")
async def get_shared_household_settings(user: AuthenticatedUser = Depends(require_authorized_user)):
    started_at = time.perf_counter()
    try:
        household_settings = await asyncio.to_thread(get_household_settings, user.household_id)
        await _record_activity_safely(user.household_id, duration_ms=_elapsed_ms(started_at), firestore_reads=1)
        return {"success": True, "settings": household_settings}
    except SharedStorageError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc


@router.put("/household/settings")
async def put_shared_household_settings(
    payload: HouseholdSettingsWrite, user: AuthenticatedUser = Depends(require_authorized_user)
):
    started_at = time.perf_counter()
    try:
        household_settings = await asyncio.to_thread(save_household_settings, user.household_id, payload, user)
        await _record_activity_safely(user.household_id, duration_ms=_elapsed_ms(started_at), firestore_reads=1, firestore_writes=1)
        return {"success": True, "settings": household_settings}
    except SharedStorageError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc


@router.post("/household/categories/reassign")
async def post_category_reassign(payload: CategoryReassign, user: AuthenticatedUser = Depends(require_authorized_user)):
    reservation = _reserve_bulk_edit(user)
    started_at = time.perf_counter()
    try:
        result = dict(await asyncio.to_thread(reassign_category, user.household_id, payload, user))
        affected = int(result.get("affected_receipts") or 0)
        # 全件を読んだ件数（利用量の記録にだけ使い、応答には含めない）。
        scanned = int(result.pop("scanned_receipts", 0) or 0)
        _settle_bulk_edit(user, reservation, max(scanned, affected))
        await _record_activity_safely(user.household_id, duration_ms=_elapsed_ms(started_at), firestore_reads=max(2, scanned + 1, affected), firestore_writes=affected + 1)
        return {"success": True, **result}
    except SettingsNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except SharedStorageError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.get("/auth/me")
async def auth_me(user: AuthenticatedUser = Depends(require_session_user)):
    return {
        "authenticated": True,
        "user": user.model_dump(exclude={"households"}),
        "household": {
            "id": user.household_id,
            "name": user.household_name,
            "role": user.household_role,
        },
        "households": user.households,
    }


@router.get("/household/members")
async def get_household_members(user: AuthenticatedUser = Depends(require_authorized_user)):
    started_at = time.perf_counter()
    try:
        result = await asyncio.to_thread(list_household_members, user)
        # 結果が0件の問い合わせも、1回の読み取りとして数えられる。
        reads = max(1, len(result.get("members") or [])) + max(1, len(result.get("invitations") or []))
        await _record_activity_safely(user.household_id, duration_ms=_elapsed_ms(started_at), firestore_reads=reads)
        return {"success": True, "household": {"id": user.household_id, "name": user.household_name, "role": user.household_role}, **result}
    except TenantStorageError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc


@router.get("/household/invitations/incoming")
async def get_incoming_household_invitations(user: AuthenticatedUser = Depends(require_session_user)):
    started_at = time.perf_counter()
    try:
        invitations = await asyncio.to_thread(list_incoming_invitations, user)
        await _record_activity_safely(user.household_id, duration_ms=_elapsed_ms(started_at), firestore_reads=max(1, len(invitations)))
        return {"success": True, "invitations": invitations, "count": len(invitations)}
    except TenantStorageError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc


@router.post("/household/invitations", status_code=201)
async def create_household_invitation(payload: HouseholdInviteCreate, user: AuthenticatedUser = Depends(require_authorized_user)):
    started_at = time.perf_counter()
    try:
        invitation = await asyncio.to_thread(invite_household_member, payload.email, user)
        # 現在のメンバー確認と返事待ちの招待の確認、および招待1件の書き込み。
        await _record_activity_safely(user.household_id, duration_ms=_elapsed_ms(started_at), firestore_reads=2, firestore_writes=1)
        return {"success": True, "invitation": invitation}
    except TenantStorageError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc


@router.post("/household/invitations/{invitation_id}/accept")
async def accept_household_invitation(invitation_id: str, user: AuthenticatedUser = Depends(require_session_user)):
    started_at = time.perf_counter()
    try:
        household = await asyncio.to_thread(accept_invitation, invitation_id, user)
        await _record_activity_safely(household["id"], duration_ms=_elapsed_ms(started_at), firestore_reads=3, firestore_writes=2)
        return {"success": True, "household": household}
    except TenantStorageError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc


@router.post("/household/invitations/{invitation_id}/decline")
async def decline_household_invitation(invitation_id: str, user: AuthenticatedUser = Depends(require_session_user)):
    started_at = time.perf_counter()
    try:
        await asyncio.to_thread(decline_invitation, invitation_id, user)
        await _record_activity_safely(user.household_id, duration_ms=_elapsed_ms(started_at), firestore_reads=1, firestore_writes=1)
        return {"success": True}
    except TenantStorageError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc


@router.delete("/household/invitations/{invitation_id}")
async def delete_household_invitation(invitation_id: str, user: AuthenticatedUser = Depends(require_authorized_user)):
    try:
        await asyncio.to_thread(cancel_invitation, invitation_id, user)
    except TenantStorageError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    return {"success": True}


@router.delete("/household/members/{subject}")
async def delete_household_member(subject: str, user: AuthenticatedUser = Depends(require_authorized_user)):
    try:
        await asyncio.to_thread(remove_household_member, subject, user)
    except TenantStorageError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    return {"success": True}


@router.post("/household/leave")
async def post_leave_household(user: AuthenticatedUser = Depends(require_authorized_user)):
    started_at = time.perf_counter()
    try:
        result = await asyncio.to_thread(leave_household, user)
        await _record_activity_safely(result["fallback_household_id"], duration_ms=_elapsed_ms(started_at), firestore_reads=1, firestore_writes=1)
        return {"success": True, **result}
    except TenantStorageError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc


@router.get("/admin/signup-requests")
async def get_signup_requests(user: AuthenticatedUser = Depends(require_authorized_user)):
    requests = await asyncio.to_thread(list_signup_requests, user)
    return {"success": True, "requests": requests, "count": len(requests)}


@router.post("/admin/signup-requests/{subject}/approve")
async def approve_signup_request(subject: str, user: AuthenticatedUser = Depends(require_authorized_user)):
    approved = await asyncio.to_thread(approve_signup, subject, user)
    return {"success": True, "user": approved}


@router.get("/admin/users")
async def get_platform_users(user: AuthenticatedUser = Depends(require_authorized_user)):
    users = await asyncio.to_thread(list_platform_users, user)
    return {"success": True, "users": users, "count": len(users)}


@router.post("/admin/users/{subject}/ban")
async def ban_platform_user(subject: str, user: AuthenticatedUser = Depends(require_authorized_user)):
    await asyncio.to_thread(ban_user, subject, user)
    return {"success": True}


@router.post("/admin/users/{subject}/unban")
async def unban_platform_user(subject: str, user: AuthenticatedUser = Depends(require_authorized_user)):
    await asyncio.to_thread(unban_user, subject, user)
    return {"success": True}


@router.get("/billing/summary")
async def get_billing_summary(
    user: AuthenticatedUser = Depends(require_authorized_user),
    period: str = "",
):
    require_household_owner(user)
    try:
        summary = await asyncio.to_thread(get_household_summary, user.household_id, period)
        return {"success": True, **summary}
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except BillingStorageError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc


@router.get("/admin/billing/households")
async def get_admin_billing_households(
    user: AuthenticatedUser = Depends(require_authorized_user),
    period: str = "",
):
    require_platform_admin(user)
    try:
        payload = await asyncio.to_thread(list_household_summaries, period)
        return {"success": True, **payload}
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except BillingStorageError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc


@router.patch("/admin/billing/households/{household_id}")
async def update_admin_household_image_limit(
    household_id: str,
    payload: HouseholdImageLimitAdminUpdate,
    user: AuthenticatedUser = Depends(require_authorized_user),
):
    """管理者が、家計簿ごとの「1か月にAIで読み取れる枚数」を変える（null で全体の設定に戻す）。"""
    require_platform_admin(user)
    try:
        summary = await asyncio.to_thread(
            set_household_image_limit,
            household_id,
            payload.monthly_image_limit,
            admin=user,
        )
        return {"success": True, **summary}
    except HouseholdNotFound as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except BillingStorageError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc


@router.get("/health")
async def health_check():
    return {
        "status": "ok",
        "service": "次世代家計簿 API",
        "shared_storage": bool(settings.FIRESTORE_DATABASE and settings.GCS_BUCKET_NAME),
        "multi_household": True,
    }
