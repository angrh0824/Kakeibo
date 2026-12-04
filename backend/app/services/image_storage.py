"""Receipt image compression and optional Google Cloud Storage integration."""

from __future__ import annotations

from collections import OrderedDict
from datetime import datetime, timedelta, timezone
from io import BytesIO
import hashlib
import re
import threading
import uuid
from typing import Any, Dict, Optional, Tuple

from PIL import Image, ImageOps, PngImagePlugin

from app.config import settings

# PNGに入れられる文字情報（写真の読み取りには使わない）を展開するときの上限。
# Pillowの既定（64MB）のままだと、小さなファイルでもメモリを大きく使わせられる。超える画像は、読めない画像として断る。
PngImagePlugin.MAX_TEXT_MEMORY = 1024 * 1024

_THUMBNAIL_CACHE_MAX_ITEMS = 160
_THUMBNAIL_CACHE: "OrderedDict[Tuple[str, str], Tuple[bytes, str]]" = OrderedDict()
_THUMBNAIL_CACHE_LOCK = threading.Lock()
# 写真を開いて縮小する処理は、1枚でも数十MBのメモリを使う。同時に進める数を絞り、
# 利用が重なったときにサーバーのメモリが足りなくなって全員の処理が止まるのを防ぐ。
_IMAGE_WORK_SLOTS = threading.BoundedSemaphore(2)
# 受け付ける画素数の上限は、「開くときに必要なメモリ」で決める（512MBのサーバーで2枚を同時に開いても足りるように）。
# ふつうのJPEGは読み込む前に縮小できるので、大きな写真も受け付ける。
MAX_PIXELS_JPEG = 50_000_000
# 色の成分を何回かに分けて保存したJPEG（プログレッシブ形式など）は、縮小して読んでも元の大きさ分の作業領域が要るので、
# 上限を下げる。
MAX_PIXELS_PROGRESSIVE_JPEG = 12_000_000
# それ以外の形式（PNGなど）は丸ごと展開するので、さらに小さくする。
MAX_PIXELS_OTHER = 10_000_000
# WebP は、展開するときに画素数の割に多くのメモリを使う（実測で1000万画素あたり約150MB。PNGの約2倍）。
# ほかの形式と同じくらいのメモリ（1枚あたり約80MB）に収まるよう、上限を下げる。
MAX_PIXELS_WEBP = 5_000_000
# 開くのは、写真として受け付ける形式だけにする。アイコン（ICO・ICNS）のように「開いた時点で中身を展開する」形式や、
# JPEG 2000 のように展開に大量のメモリを使う形式は、画素数を確かめる前にメモリを使ってしまう。
# （2枚組のJPEGである MPO は、JPEG と同じ入口で開かれるので、ここに書かなくても受け付ける。）
ALLOWED_IMAGE_FORMATS = ("JPEG", "PNG", "WEBP")


class ImageStorageError(RuntimeError):
    """Raised when receipt image compression or Cloud Storage access fails."""


class ImageInputError(ImageStorageError):
    """Raised when the uploaded file itself cannot be used (empty, too large or not an image)."""


def _decode_reduced(source: Image.Image, max_dimension: int) -> None:
    """Ask the JPEG decoder for a smaller picture before any pixel is decoded.

    A 48-megapixel photo decoded at full size needs well over 100 MB per copy. Decoding it
    at 1/2, 1/4 or 1/8 scale (never below the size we keep) needs a fraction of that.
    Other formats ignore this request and are decoded at full size.
    """
    if source.format not in ("JPEG", "MPO"):
        return
    long_side = max(source.size)
    if long_side <= max_dimension:
        return
    scale = max_dimension / long_side
    requested = (max(1, int(source.width * scale)), max(1, int(source.height * scale)))
    source.draft("RGB", requested)


def _jpeg_has_several_scans(image_bytes: bytes) -> bool:
    """JPEGの色の成分が、何回かに分けて保存されているか（プログレッシブ形式を含む）。

    分けて保存されたJPEGは、縮小して読むときも元の大きさ分の作業領域が要る。最初のひとまとまり（走査）に
    入っている成分の数が、画像全体の成分の数より少なければ、分けて保存されている。
    並びを読み取れないときは、安全のため「分けて保存されている」として扱う（上限が低いほうになる）。
    """
    data = image_bytes
    size = len(data)
    if size < 4 or data[0] != 0xFF or data[1] != 0xD8:
        return True
    position = 2
    frame_components = 0
    progressive = False
    while position + 4 <= size:
        if data[position] != 0xFF:
            return True
        marker = data[position + 1]
        if marker == 0xFF:
            # 詰め物の 0xFF は読み飛ばす。
            position += 1
            continue
        if marker == 0x01 or 0xD0 <= marker <= 0xD8:
            # 長さを持たない印。
            position += 2
            continue
        if marker == 0xD9:
            return True
        if marker < 0xC0:
            # JPEGの印として使われない値（0x00 など）。画像を開く側はここを読み飛ばして、すぐ後ろを読み進める。
            # 長さを持つ区切りとして飛び越えると本物の並びを見落とすので、読み取れないものとして扱う。
            return True
        length = int.from_bytes(data[position + 2:position + 4], "big")
        if length < 2:
            return True
        body = position + 4
        if 0xC0 <= marker <= 0xCF and marker not in (0xC4, 0xC8, 0xCC):
            # 画像全体の情報（大きさと、色の成分の数）。
            if body + 6 > size:
                return True
            frame_components = data[body + 5]
            progressive = marker in (0xC2, 0xC6, 0xCA, 0xCE)
        elif marker == 0xDA:
            # 最初の走査。ここに入っている成分の数を見る。
            if body >= size or not frame_components:
                return True
            return progressive or data[body] < frame_components
        position += 2 + length
    return True


def _pixel_limit(source: Image.Image, image_bytes: bytes) -> int:
    if source.format in ("JPEG", "MPO"):
        several_scans = bool(source.info.get("progressive")) or _jpeg_has_several_scans(image_bytes)
        return MAX_PIXELS_PROGRESSIVE_JPEG if several_scans else MAX_PIXELS_JPEG
    if source.format == "WEBP":
        return MAX_PIXELS_WEBP
    return MAX_PIXELS_OTHER


def _flatten_to_rgb(image: Image.Image) -> Image.Image:
    if "A" in image.getbands():
        # すでにRGBAなら複製しない（透過つきの大きな画像で無駄なメモリを使わない）。
        # 白黒＋透過（LA）も、作り直さずにそのまま貼れる（作り直すと、元の大きさの写しが1つ余計に要る）。
        rgba = image if image.mode in ("RGBA", "LA") else image.convert("RGBA")
        background = Image.new("RGB", rgba.size, "white")
        # 透過の情報は rgba 自身から読ませる（別に取り出すと、その分のメモリが余計に要る）。
        background.paste(rgba, mask=rgba)
        return background
    # すでにRGBなら複製しない（大きな写真で無駄なメモリを使わない）。
    return image if image.mode == "RGB" else image.convert("RGB")


def compress_receipt_image(image_bytes: bytes) -> Tuple[bytes, str]:
    """Normalize a receipt image to a smaller, OCR-friendly JPEG."""
    if not image_bytes:
        raise ImageInputError("画像データが空です。")
    if len(image_bytes) > settings.RECEIPT_IMAGE_MAX_UPLOAD_BYTES:
        raise ImageInputError(
            f"画像サイズが上限（{settings.RECEIPT_IMAGE_MAX_UPLOAD_BYTES // 1000000}MB）を超えています。"
        )

    with _IMAGE_WORK_SLOTS:
        return _compress_receipt_image(image_bytes)


def _compress_receipt_image(image_bytes: bytes) -> Tuple[bytes, str]:
    try:
        with Image.open(BytesIO(image_bytes), formats=ALLOWED_IMAGE_FORMATS) as source:
            if source.width * source.height > _pixel_limit(source, image_bytes):
                raise ImageInputError("画像の解像度が高すぎます。")

            max_dimension = max(640, int(settings.RECEIPT_IMAGE_MAX_DIMENSION))
            _decode_reduced(source, max_dimension)
            # 向きの補正はその場で行う（補正が要らない写真まで丸ごと複製すると、大きな画像でメモリが倍要る）。
            ImageOps.exif_transpose(source, in_place=True)
            source.load()
            image = _flatten_to_rgb(source)
            if image is not source:
                # 別の画像に作り直した後は、元の画像はもう使わない。縮小の作業に入る前に手放して、メモリを空ける。
                source.close()

            image.thumbnail((max_dimension, max_dimension), Image.Resampling.LANCZOS)

            quality = min(95, max(45, int(settings.RECEIPT_IMAGE_JPEG_QUALITY)))
            encoded = b""
            for _ in range(8):
                output = BytesIO()
                image.save(
                    output,
                    format="JPEG",
                    quality=quality,
                    optimize=True,
                    progressive=True,
                )
                encoded = output.getvalue()
                if len(encoded) <= settings.RECEIPT_IMAGE_MAX_BYTES:
                    break

                if quality > 52:
                    quality = max(45, quality - 8)
                    continue

                width, height = image.size
                if max(width, height) <= 640:
                    break
                resized = (max(640, int(width * 0.85)), max(640, int(height * 0.85)))
                image = image.resize(resized, Image.Resampling.LANCZOS)

            return encoded, "image/jpeg"
    except ImageStorageError:
        raise
    except Exception as exc:
        # 壊れたEXIFなど、Pillowが投げる例外は形式がまちまちなので、すべて入力の問題として扱う。
        raise ImageInputError("画像を読み込めませんでした。JPEGまたはPNGの写真を選んでください。") from exc


_storage_client_lock = threading.Lock()
_shared_storage_client: Any = None


def _storage_client() -> Any:
    """Cloud Storageへの接続。1つ作って使い回す（毎回作ると、認証と接続のやり直しで遅くなる）。"""
    global _shared_storage_client
    if _shared_storage_client is not None:
        return _shared_storage_client
    with _storage_client_lock:
        if _shared_storage_client is None:
            try:
                from google.cloud import storage
            except ImportError as exc:
                raise ImageStorageError(
                    "google-cloud-storageがインストールされていません。"
                ) from exc

            try:
                _shared_storage_client = storage.Client()
            except Exception as exc:
                raise ImageStorageError(
                    "Google Cloud Storageの認証に失敗しました。"
                ) from exc
        return _shared_storage_client


def _prefix() -> str:
    return (settings.GCS_RECEIPT_PREFIX or "receipts").strip("/") or "receipts"


def _validate_object_name(object_name: str) -> str:
    normalized = str(object_name or "").strip().lstrip("/")
    prefix = _prefix()
    if not normalized.startswith(f"{prefix}/"):
        raise ImageStorageError("画像参照先が不正です。")
    return normalized


def _safe_household_id(household_id: str) -> str:
    return re.sub(r"[^a-zA-Z0-9_-]", "-", household_id or "").strip("-")


def validate_household_image(object_name: str, household_id: str) -> str:
    """Accept only images stored in the household's own folder.

    Images saved before per-household folders existed (``receipts/2026/...``) belong to
    the original family household and stay readable there.
    """
    from app.services.tenant_service import legacy_household_id

    normalized = _validate_object_name(object_name)
    prefix = _prefix()
    safe_household_id = _safe_household_id(household_id)
    if safe_household_id and normalized.startswith(f"{prefix}/{safe_household_id}/"):
        return normalized
    if household_id == legacy_household_id() and re.match(rf"^{re.escape(prefix)}/\d{{4}}/", normalized):
        return normalized
    raise ImageStorageError("画像参照先が不正です。")


def upload_receipt_image(image_bytes: bytes, household_id: str) -> Optional[Dict[str, Any]]:
    """Upload a compressed image under the selected household namespace."""
    if not settings.GCS_BUCKET_NAME:
        return None

    safe_household_id = _safe_household_id(household_id)
    if not safe_household_id:
        raise ImageStorageError("画像を保存する家計簿が選択されていません。")
    digest = hashlib.sha256(image_bytes).hexdigest()[:16]
    object_name = (
        f"{_prefix()}/{safe_household_id}/{datetime.now(timezone.utc):%Y/%m}/"
        f"{digest}-{uuid.uuid4().hex}.jpg"
    )
    try:
        client = _storage_client()
        blob = client.bucket(settings.GCS_BUCKET_NAME).blob(object_name)
        blob.upload_from_string(image_bytes, content_type="image/jpeg")
    except ImageStorageError:
        raise
    except Exception as exc:
        raise ImageStorageError("Google Cloud Storageへの画像保存に失敗しました。") from exc

    return {
        "provider": "gcs",
        "bucket": settings.GCS_BUCKET_NAME,
        "object_name": object_name,
        "content_type": "image/jpeg",
        "size_bytes": len(image_bytes),
        "sha256": digest,
    }


def create_receipt_image_signed_url(object_name: str) -> str:
    """Create a short-lived read URL for a stored receipt image."""
    object_name = _validate_object_name(object_name)
    if not settings.GCS_BUCKET_NAME:
        raise ImageStorageError("GCS_BUCKET_NAMEが設定されていません。")

    try:
        client = _storage_client()
        blob = client.bucket(settings.GCS_BUCKET_NAME).blob(object_name)
        return blob.generate_signed_url(
            version="v4",
            expiration=timedelta(seconds=max(60, settings.GCS_SIGNED_URL_TTL_SECONDS)),
            method="GET",
        )
    except ImageStorageError:
        raise
    except Exception as exc:
        raise ImageStorageError("画像閲覧用URLの発行に失敗しました。") from exc


def delete_receipt_image(object_name: str) -> bool:
    """Delete a stored receipt image, returning False when storage is disabled."""
    object_name = _validate_object_name(object_name)
    evict_cached_thumbnail(object_name)
    if not settings.GCS_BUCKET_NAME:
        return False

    try:
        client = _storage_client()
        client.bucket(settings.GCS_BUCKET_NAME).blob(object_name).delete()
        return True
    except ImageStorageError:
        raise
    except Exception as exc:
        raise ImageStorageError("Google Cloud Storage上の画像削除に失敗しました。") from exc


def create_receipt_thumbnail(
    image_bytes: bytes,
    max_dimension: int = 480,
    quality: int = 74,
) -> Tuple[bytes, str]:
    """Generate a compact JPEG thumbnail for the receipt photo gallery."""
    if not image_bytes:
        return b"", "image/jpeg"
    try:
        with _IMAGE_WORK_SLOTS, Image.open(BytesIO(image_bytes), formats=ALLOWED_IMAGE_FORMATS) as source:
            size = max(160, int(max_dimension))
            _decode_reduced(source, size)
            image = ImageOps.exif_transpose(source)
            image.load()
            image = _flatten_to_rgb(image)
            image.thumbnail((size, size), Image.Resampling.LANCZOS)
            output = BytesIO()
            image.save(
                output,
                format="JPEG",
                quality=min(90, max(50, int(quality))),
                optimize=True,
                progressive=True,
            )
            return output.getvalue(), "image/jpeg"
    except Exception:
        return image_bytes, "image/jpeg"


def _thumb_cache_key(object_name: str) -> Tuple[str, str]:
    return (settings.GCS_BUCKET_NAME or "", object_name)


def get_cached_thumbnail(object_name: str) -> Optional[Tuple[bytes, str]]:
    key = _thumb_cache_key(object_name)
    with _THUMBNAIL_CACHE_LOCK:
        entry = _THUMBNAIL_CACHE.get(key)
        if entry is None:
            return None
        _THUMBNAIL_CACHE.move_to_end(key)
        return entry


def put_cached_thumbnail(object_name: str, data: bytes, content_type: str) -> None:
    if not data:
        return
    key = _thumb_cache_key(object_name)
    with _THUMBNAIL_CACHE_LOCK:
        _THUMBNAIL_CACHE[key] = (data, content_type)
        _THUMBNAIL_CACHE.move_to_end(key)
        while len(_THUMBNAIL_CACHE) > _THUMBNAIL_CACHE_MAX_ITEMS:
            _THUMBNAIL_CACHE.popitem(last=False)


def evict_cached_thumbnail(object_name: str) -> None:
    key = _thumb_cache_key(object_name)
    with _THUMBNAIL_CACHE_LOCK:
        _THUMBNAIL_CACHE.pop(key, None)


def clear_thumbnail_cache() -> None:
    with _THUMBNAIL_CACHE_LOCK:
        _THUMBNAIL_CACHE.clear()


def download_receipt_image(object_name: str) -> Tuple[bytes, str]:
    """Download a private receipt image for authenticated API streaming."""
    object_name = _validate_object_name(object_name)
    if not settings.GCS_BUCKET_NAME:
        raise ImageStorageError("GCS_BUCKET_NAMEが設定されていません。")

    try:
        client = _storage_client()
        blob = client.bucket(settings.GCS_BUCKET_NAME).blob(object_name)
        content = blob.download_as_bytes()
        return content, blob.content_type or "image/jpeg"
    except ImageStorageError:
        raise
    except Exception as exc:
        raise ImageStorageError("レシート画像を読み込めませんでした。") from exc
