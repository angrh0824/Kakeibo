from pathlib import Path
from pydantic_settings import BaseSettings

class Settings(BaseSettings):
    APP_NAME: str = "次世代家計簿 API"
    DEBUG: bool = True
    HOST: str = "0.0.0.0"
    PORT: int = 8000
    FRONTEND_ORIGINS: str = "*"
    AUTH_REQUIRED: bool = False
    GOOGLE_OAUTH_CLIENT_ID: str = ""
    ALLOWED_USER_EMAILS: str = ""
    PLATFORM_ADMIN_EMAILS: str = ""
    LEGACY_HOUSEHOLD_ID: str = "family-main"
    LEGACY_HOUSEHOLD_NAME: str = "わが家の家計簿"
    ALLOW_SIGNUP_REQUESTS: bool = True
    
    OPENROUTER_API_KEY: str = ""
    DEFAULT_AI_MODEL: str = "google/gemini-2.5-flash-lite"
    FIRESTORE_DATABASE: str = "(default)"
    GCS_BUCKET_NAME: str = ""
    GCS_RECEIPT_PREFIX: str = "receipts"
    GCS_SIGNED_URL_TTL_SECONDS: int = 900
    RECEIPT_IMAGE_MAX_UPLOAD_BYTES: int = 15000000
    RECEIPT_IMAGE_MAX_BYTES: int = 1500000
    RECEIPT_IMAGE_MAX_DIMENSION: int = 1800
    RECEIPT_IMAGE_JPEG_QUALITY: int = 82

    # ===== 費用の天井（人数が増えても、1つの家計簿・1人が生む費用に上限をつける） =====
    # 1つの家計簿が1か月にAIで読み取れる写真の枚数。0にするとこの仕組み自体を止める。
    # 家計簿ごとに変えたいときは、Firestoreの households/{ID} に monthly_image_limit を入れる（0でその家計簿だけ無制限）。
    MONTHLY_ANALYSIS_IMAGE_LIMIT: int = 300
    # AIの返答の長さの上限（0で指定しない）。異常に長い返答で費用が跳ね上がるのを防ぐ。
    AI_MAX_OUTPUT_TOKENS: int = 8000
    # 読み取りリクエスト全体の大きさの上限。これを超える送信は、中身を読み込む前に断る。
    ANALYZE_MAX_REQUEST_BYTES: int = 33554432
    # 同じ人が「全件の読み込み」をやり直せる回数（WINDOW秒の間にCOUNT回まで。0で制限しない）。
    FULL_SYNC_LIMIT_COUNT: int = 30
    FULL_SYNC_LIMIT_WINDOW_SECONDS: int = 600
    # 同じ人が「品名の一括変更」「カテゴリの付け替え」を行える回数（どちらも全件を読み、該当分を書き換える重い処理。
    # WINDOW秒の間にCOUNT回まで。0で制限しない）。
    BULK_EDIT_LIMIT_COUNT: int = 20
    BULK_EDIT_LIMIT_WINDOW_SECONDS: int = 600
    # ===== 利用量の記録と、費用の目安 =====
    # 家計簿ごとの利用量を記録し、公開単価から費用の目安を出す（運営者が費用を見張るため。利用料の請求はしない）。
    # 設定名の BILLING_ は以前の名残で、互換のためそのままにしている。
    BILLING_ENABLED: bool = False
    BILLING_USD_JPY_RATE: float = 150.0
    BILLING_CLOUD_RUN_VCPU: float = 1.0
    BILLING_CLOUD_RUN_MEMORY_GIB: float = 0.5
    BILLING_CLOUD_RUN_CPU_USD_PER_SECOND: float = 0.000024
    BILLING_CLOUD_RUN_MEMORY_USD_PER_GIB_SECOND: float = 0.0000025
    BILLING_CLOUD_RUN_REQUEST_USD_PER_MILLION: float = 0.40
    BILLING_FIRESTORE_READ_USD_PER_100K: float = 0.03
    BILLING_FIRESTORE_WRITE_USD_PER_100K: float = 0.09
    BILLING_FIRESTORE_DELETE_USD_PER_100K: float = 0.01
    BILLING_GCS_STORAGE_USD_PER_GIB_MONTH: float = 0.023
    BILLING_GCS_CLASS_A_USD_PER_1000: float = 0.005
    BILLING_GCS_CLASS_B_USD_PER_1000: float = 0.0004
    BILLING_GCS_EGRESS_USD_PER_GIB: float = 0.12
    
    class Config:
        env_file = str(Path(__file__).resolve().parents[1] / ".env")
        env_file_encoding = "utf-8"
        extra = "ignore"

settings = Settings()
