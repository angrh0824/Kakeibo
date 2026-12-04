import asyncio
import gzip
import logging
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from starlette.datastructures import Headers, MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.config import settings
from app.api.endpoints import router as api_router

logging.basicConfig(level=logging.INFO if settings.DEBUG else logging.WARNING)
logger = logging.getLogger(__name__)

# データベースや画像置き場とのやり取りは「待ち」がほとんどなので、同時に進められる数を増やす。
# 既定値（1CPUでは5本）のままだと、利用が重なったときに順番待ちで全員が遅くなる。
WORKER_THREADS = 32
# この大きさ未満の応答は、圧縮しても通信量がほとんど減らないのでそのまま返す。
GZIP_MINIMUM_BYTES = 1024
# これより大きい応答の圧縮は、ほかのリクエストを止めないよう別スレッドで行う。
GZIP_OFFLOAD_BYTES = 64 * 1024
COMPRESSIBLE_CONTENT_TYPES = ("application/json", "text/")
CORS_PREFLIGHT_MAX_AGE_SECONDS = 7200


class JsonGZipMiddleware:
    """Compress JSON and text responses for browsers that accept gzip.

    Record lists are repetitive JSON and shrink to roughly a tenth, which cuts both the
    transfer cost and the wait on mobile networks. Photos are already compressed, so they
    are passed through untouched.
    """

    def __init__(self, app: ASGIApp, minimum_size: int = GZIP_MINIMUM_BYTES, compresslevel: int = 6) -> None:
        self.app = app
        self.minimum_size = minimum_size
        self.compresslevel = compresslevel

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or "gzip" not in Headers(scope=scope).get("accept-encoding", "").lower():
            await self.app(scope, receive, send)
            return

        start: Message = {}
        chunks: list[bytes] = []
        passthrough = False

        async def send_compressed(message: Message) -> None:
            nonlocal start, passthrough
            if message["type"] == "http.response.start":
                headers = Headers(raw=message["headers"])
                content_type = headers.get("content-type", "").lower()
                if "content-encoding" in headers or not content_type.startswith(COMPRESSIBLE_CONTENT_TYPES):
                    passthrough = True
                    await send(message)
                else:
                    # 本文の大きさが分かるまで、ヘッダーを送るのを待つ。
                    start = message
                return
            if passthrough or message["type"] != "http.response.body":
                await send(message)
                return

            chunks.append(message.get("body", b""))
            if message.get("more_body", False):
                return
            body = b"".join(chunks)
            if len(body) >= self.minimum_size:
                if len(body) >= GZIP_OFFLOAD_BYTES:
                    body = await asyncio.to_thread(gzip.compress, body, self.compresslevel)
                else:
                    body = gzip.compress(body, self.compresslevel)
                headers = MutableHeaders(raw=start["headers"])
                headers["Content-Encoding"] = "gzip"
                headers["Content-Length"] = str(len(body))
                headers.add_vary_header("Accept-Encoding")
            await send(start)
            await send({"type": "http.response.body", "body": body, "more_body": False})

        await self.app(scope, receive, send_compressed)


class UnhandledErrorMiddleware:
    """Turn an unexpected error into a JSON 500 that the browser is allowed to read.

    Starlette answers unhandled errors in its outermost layer, outside the CORS layer, so the
    browser blocks that answer and the app can only report a connection problem. Answering
    here, inside the CORS layer, lets the app tell the user that the server had a problem.
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        response_started = False

        async def send_tracking(message: Message) -> None:
            nonlocal response_started
            if message["type"] == "http.response.start":
                response_started = True
            await send(message)

        try:
            await self.app(scope, receive, send_tracking)
        except Exception:
            logger.error(
                "Unhandled error while serving %s %s", scope.get("method"), scope.get("path"), exc_info=True
            )
            if response_started:
                # 返事を送り始めた後では差し替えられない。
                raise
            response = JSONResponse(
                {"detail": "サーバーで問題が起きました。時間をおいてもう一度お試しください。"},
                status_code=500,
            )
            await response(scope, receive, send)


@asynccontextmanager
async def lifespan(_: FastAPI):
    executor = ThreadPoolExecutor(max_workers=WORKER_THREADS, thread_name_prefix="kakeibo-io")
    asyncio.get_running_loop().set_default_executor(executor)
    try:
        yield
    finally:
        # サーバーが止まる前に、まだ保存していない利用量を書き出す。
        try:
            from app.services.billing_service import flush_cloud_activity

            await asyncio.to_thread(flush_cloud_activity)
        except Exception:
            logger.warning("Buffered usage could not be written on shutdown", exc_info=True)


# ログイン必須の本番環境では、API一覧（/docs など）を外部に公開しない。
expose_docs = not settings.AUTH_REQUIRED
app = FastAPI(
    title=settings.APP_NAME,
    description="OpenRouterマルチモーダルAIを用いた次世代家計簿 API",
    version="2.0.0",
    docs_url="/docs" if expose_docs else None,
    redoc_url="/redoc" if expose_docs else None,
    openapi_url="/openapi.json" if expose_docs else None,
    lifespan=lifespan,
)
frontend_origins = [origin.strip() for origin in settings.FRONTEND_ORIGINS.split(",") if origin.strip()]
if not frontend_origins:
    frontend_origins = ["*"]

# 後から追加したものほど外側で動く。圧縮を内側、CORSを外側にして、
# 圧縮した応答にもCORSのヘッダーが付くようにする。
app.add_middleware(JsonGZipMiddleware)
# 想定外のエラーも、CORSの内側で返事にする（ブラウザーが読める形で「サーバーの問題」と伝えるため）。
app.add_middleware(UnhandledErrorMiddleware)

# CORS の許可設定 (フロントエンドからのリクエストを許可)
app.add_middleware(
    CORSMiddleware,
    allow_origins=frontend_origins,
    allow_credentials=frontend_origins != ["*"],
    allow_methods=["*"],
    allow_headers=["*"],
    # ブラウザーが事前確認（プリフライト）の結果を保持できる時間。長くするほど、
    # 同じ操作のたびに発生する余分な通信が減る（Chromeの上限は2時間）。
    max_age=CORS_PREFLIGHT_MAX_AGE_SECONDS,
)

# API ルーターの登録
app.include_router(api_router, prefix="/api")

if __name__ == "__main__":
    import uvicorn
    uvicorn.run("app.main:app", host=settings.HOST, port=settings.PORT, reload=settings.DEBUG)
