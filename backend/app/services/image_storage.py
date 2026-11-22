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

from PIL import Image, ImageOps

from app.config import settings

_THUMBNAIL_CACHE_MAX_ITEMS = 160
_THUMBNAIL_CACHE: "OrderedDict[Tuple[str, str], Tuple[bytes, str]]" = OrderedDict()
_THUMBNAIL_CACHE_LOCK = threading.Lock()


class ImageStorageError(RuntimeError):
    """Raised when receipt image compression or Cloud Storage access fails."""


class ImageInputError(ImageStorageError):
    """Raised when the uploaded file itself cannot be used (empty, too large or not an image)."""


def compress_receipt_image(image_bytes: bytes) -> Tuple[bytes, str]:
    """Normalize a receipt image to a smaller, OCR-friendly JPEG."""
    if not image_bytes:
        raise ImageInputError("画像データが空です。")
    if len(image_bytes) > settings.RECEIPT_IMAGE_MAX_UPLOAD_BYTES:
        raise ImageInputError(
            f"画像サイズが上限（{settings.RECEIPT_IMAGE_MAX_UPLOAD_BYTES // 1000000}MB）を超えています。"
        )

    try:
        with Image.open(BytesIO(image_bytes)) as source:
            if source.width * source.height > 50_000_000:
                raise ImageInputError("画像の解像度が高すぎます。")

            image = ImageOps.exif_transpose(source)
            image.load()
            if "A" in image.getbands():
                rgba = image.convert("RGBA")
                background = Image.new("RGB", rgba.size, "white")
                background.paste(rgba, mask=rgba.getchannel("A"))
                image = background
            else:
                image = image.convert("RGB")

            max_dimension = max(640, int(settings.RECEIPT_IMAGE_MAX_DIMENSION))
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


def _storage_client() -> Any:
    try:
        from google.cloud import storage
    except ImportError as exc:
        raise ImageStorageError(
            "google-cloud-storageがインストールされていません。"
        ) from exc

    try:
        return storage.Client()
    except Exception as exc:
        raise ImageStorageError(
            "Google Cloud Storageの認証に失敗しました。"
        ) from exc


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
        with Image.open(BytesIO(image_bytes)) as source:
            image = ImageOps.exif_transpose(source)
            image.load()
            if "A" in image.getbands():
                rgba = image.convert("RGBA")
                background = Image.new("RGB", rgba.size, "white")
                background.paste(rgba, mask=rgba.getchannel("A"))
                image = background
            else:
                image = image.convert("RGB")
            size = max(160, int(max_dimension))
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
