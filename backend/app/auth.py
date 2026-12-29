from __future__ import annotations

import asyncio
import logging
import re
import threading
import time
from typing import Any, Dict, List, Optional

from fastapi import Depends, Header, HTTPException, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from google.auth import exceptions as google_exceptions
from google.auth.transport import requests as google_requests
from google.oauth2 import id_token as google_id_token
from pydantic import BaseModel, Field

from app.config import settings

logger = logging.getLogger(__name__)
bearer_scheme = HTTPBearer(auto_error=False)

# Googleの署名用証明書は1日単位でしか変わらない。リクエストのたびに取りに行くと
# 遅くなり、Google側の一時的な不調でログイン確認が全員分止まるため、手元に保持して使い回す。
GOOGLE_CERTS_DEFAULT_TTL_SECONDS = 3600
GOOGLE_CERTS_MIN_TTL_SECONDS = 300
GOOGLE_CERTS_MAX_TTL_SECONDS = 6 * 3600
# 知らない鍵IDのトークンが来たときの取り直しは、この間隔より短くは行わない
# （でたらめなトークンを大量に送られても、Googleへの問い合わせが増えないようにする）。
GOOGLE_CERTS_FORCED_REFRESH_INTERVAL_SECONDS = 60
# 証明書の取得を待つ時間の上限。ライブラリの既定は120秒で、Google側が不調のあいだ、
# 取り直しを待つリクエストが処理用の枠を長時間ふさいでしまう。
GOOGLE_CERTS_FETCH_TIMEOUT_SECONDS = 5
# 取り直しに失敗したとき、次に試すまでの間隔（その間は手元の証明書で確認を続ける）。
GOOGLE_CERTS_RETRY_AFTER_FAILURE_SECONDS = 60
# サーバーとGoogleの時計のわずかなずれで、発行直後のトークンを弾かないための許容秒数。
TOKEN_CLOCK_SKEW_SECONDS = 10


class AuthenticatedUser(BaseModel):
    subject: str
    email: str
    name: str = ""
    picture: str = ""
    status: str = ""
    is_admin: bool = False
    household_id: str = ""
    household_name: str = ""
    household_role: str = ""
    households: List[Dict[str, Any]] = Field(default_factory=list)


class _CachedResponse:
    """The parts of a transport response that google-auth reads."""

    def __init__(self, status_code: int, headers: Dict[str, str], data: bytes):
        self.status = status_code
        self.headers = headers
        self.data = data


def _ttl_from_headers(headers: Any) -> float:
    try:
        cache_control = str(headers.get("Cache-Control") or headers.get("cache-control") or "")
    except Exception:
        cache_control = ""
    match = re.search(r"max-age=(\d+)", cache_control)
    ttl = int(match.group(1)) if match else GOOGLE_CERTS_DEFAULT_TTL_SECONDS
    return float(min(GOOGLE_CERTS_MAX_TTL_SECONDS, max(GOOGLE_CERTS_MIN_TTL_SECONDS, ttl)))


class CachingCertsTransport:
    """A google-auth transport that keeps the last successful GET response per URL."""

    def __init__(self, transport_factory: Any = None):
        self._transport_factory = transport_factory or google_requests.Request
        self._transport: Any = None
        self._lock = threading.Lock()
        self._responses: Dict[str, _CachedResponse] = {}
        self._expires_at: Dict[str, float] = {}
        self._last_forced_refresh = 0.0

    def _underlying(self) -> Any:
        if self._transport is None:
            self._transport = self._transport_factory()
        return self._transport

    def __call__(self, url: str, method: str = "GET", **kwargs: Any) -> Any:
        if method != "GET":
            return self._underlying()(url, method=method, **kwargs)
        cached = self._responses.get(url)
        if cached is not None and time.monotonic() < self._expires_at.get(url, 0.0):
            return cached
        with self._lock:
            cached = self._responses.get(url)
            if cached is not None and time.monotonic() < self._expires_at.get(url, 0.0):
                return cached
            kwargs.setdefault("timeout", GOOGLE_CERTS_FETCH_TIMEOUT_SECONDS)
            try:
                response = self._underlying()(url, method="GET", **kwargs)
            except Exception:
                # 取り直しに失敗しても、前回の証明書が残っていればそれで確認を続ける。
                if cached is not None:
                    logger.warning("Could not refresh Google certificates; using the previous copy", exc_info=True)
                    self._retry_later(url)
                    return cached
                raise
            if getattr(response, "status", 0) == 200:
                fresh = _CachedResponse(200, dict(getattr(response, "headers", {}) or {}), response.data)
                self._responses[url] = fresh
                self._expires_at[url] = time.monotonic() + _ttl_from_headers(fresh.headers)
                return fresh
            if cached is not None:
                logger.warning(
                    "Google certificate endpoint returned %s; using the previous copy",
                    getattr(response, "status", "?"),
                )
                self._retry_later(url)
                return cached
            return response

    def _retry_later(self, url: str) -> None:
        # 不調のあいだ、すべてのリクエストが順番に取り直しを待つことがないよう、次の取り直しを少し先にする。
        self._expires_at[url] = time.monotonic() + GOOGLE_CERTS_RETRY_AFTER_FAILURE_SECONDS

    def expire_for_unknown_key(self) -> bool:
        """Drop the freshness of cached certificates so the next call fetches new ones. Rate limited."""
        with self._lock:
            now = time.monotonic()
            if self._last_forced_refresh and now - self._last_forced_refresh < GOOGLE_CERTS_FORCED_REFRESH_INTERVAL_SECONDS:
                return False
            self._last_forced_refresh = now
            self._expires_at.clear()
            return True

    def clear(self) -> None:
        with self._lock:
            self._responses.clear()
            self._expires_at.clear()
            self._last_forced_refresh = 0.0


_certs_transport = CachingCertsTransport()


def _verify_google_id_token(token: str) -> dict:
    def verify() -> dict:
        return google_id_token.verify_oauth2_token(
            token,
            _certs_transport,
            settings.GOOGLE_OAUTH_CLIENT_ID,
            clock_skew_in_seconds=TOKEN_CLOCK_SKEW_SECONDS,
        )

    try:
        return verify()
    except ValueError as exc:
        # Googleが鍵を入れ替えた直後は、保持している証明書に新しい鍵がない。一度だけ取り直す。
        if "Certificate for key id" in str(exc) and _certs_transport.expire_for_unknown_key():
            return verify()
        raise


async def _authenticate_request(
    credentials: Optional[HTTPAuthorizationCredentials],
    x_household_id: str,
    *,
    allow_household_fallback: bool,
) -> AuthenticatedUser:
    """Google IDトークン、利用状態、選択中の家計簿メンバー権限を検証します。"""
    from app.services.tenant_service import TenantStorageError, authorize_identity

    if not settings.AUTH_REQUIRED:
        identity = AuthenticatedUser(subject="local-dev", email="local-dev@localhost", name="Local user")
        return authorize_identity(
            identity,
            x_household_id,
            allow_household_fallback=allow_household_fallback,
        )

    if not settings.GOOGLE_OAUTH_CLIENT_ID:
        logger.error("AUTH_REQUIRED is enabled but GOOGLE_OAUTH_CLIENT_ID is empty")
        raise HTTPException(status_code=503, detail="認証設定が完了していません。")

    if credentials is None or credentials.scheme.lower() != "bearer":
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Googleログインが必要です。",
            headers={"WWW-Authenticate": "Bearer"},
        )

    try:
        token_info = await asyncio.to_thread(_verify_google_id_token, credentials.credentials)
    except google_exceptions.TransportError as exc:
        # Googleの証明書を取得できないだけで、トークンが不正と決まったわけではない。
        logger.warning("Google certificates could not be fetched: %s", exc)
        raise HTTPException(status_code=503, detail="Google認証を確認できませんでした。") from exc
    except (ValueError, google_exceptions.GoogleAuthError) as exc:
        logger.info("Rejected an invalid Google ID token: %s", exc)
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="ログインの有効期限が切れたか、認証情報が正しくありません。",
            headers={"WWW-Authenticate": "Bearer"},
        ) from exc
    except Exception as exc:
        logger.warning("Google ID token verification failed: %s", exc)
        raise HTTPException(status_code=503, detail="Google認証を確認できませんでした。") from exc

    email = str(token_info.get("email") or "").strip().lower()
    email_verified = token_info.get("email_verified") is True or str(token_info.get("email_verified")).lower() == "true"
    subject = str(token_info.get("sub") or "").strip()
    if not subject or not email or not email_verified:
        raise HTTPException(status_code=403, detail="確認済みのGoogleアカウントが必要です。")

    identity = AuthenticatedUser(
        subject=subject,
        email=email,
        name=str(token_info.get("name") or email),
        picture=str(token_info.get("picture") or ""),
    )
    try:
        return await asyncio.to_thread(
            authorize_identity,
            identity,
            x_household_id,
            allow_household_fallback=allow_household_fallback,
        )
    except HTTPException:
        raise
    except TenantStorageError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc


async def require_authorized_user(
    credentials: Optional[HTTPAuthorizationCredentials] = Depends(bearer_scheme),
    x_household_id: str = Header(default="", alias="X-Household-ID"),
) -> AuthenticatedUser:
    """指定された家計簿の権限を厳密に検証します（権限外の家計簿へは409で拒否し、別家計簿へ黙って切り替えない）。"""
    return await _authenticate_request(credentials, x_household_id, allow_household_fallback=False)


async def require_session_user(
    credentials: Optional[HTTPAuthorizationCredentials] = Depends(bearer_scheme),
    x_household_id: str = Header(default="", alias="X-Household-ID"),
) -> AuthenticatedUser:
    """セッション確認・招待受取用。端末に古い家計簿IDが残っていても利用できる家計簿へフォールバックします。"""
    return await _authenticate_request(credentials, x_household_id, allow_household_fallback=True)
