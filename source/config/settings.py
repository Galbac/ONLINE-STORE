import os
from datetime import tzinfo
from pathlib import Path
from typing import Literal, Optional
from urllib.parse import quote_plus
from zoneinfo import ZoneInfo

from dotenv import dotenv_values
from pydantic import AliasChoices, BaseModel, Field, PostgresDsn, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class RunConfig(BaseModel):
    host: str = "0.0.0.0"
    port: int = 8000
    production: bool = False


class ProjectName(BaseModel):
    title: str = "Grocery Store API"
    path: str = ""
    slug: str = "grocery_store"


class AddressSearchSettings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")
    photon_url: str = Field(default="", alias="PHOTON_BASE_URL")
    dadata_token: str = Field(default="", alias="DADATA_API_TOKEN", repr=False, exclude=True)
    dadata_secret: str = Field(default="", alias="DADATA_SECRET_KEY", repr=False, exclude=True)
    yandex_key: str = Field(default="", alias="YANDEX_GEOCODER_KEY", repr=False, exclude=True)


class AppSettings(BaseSettings):
    name: str = Field(default="supermarket-api", alias="APP_NAME")
    version: str = Field(default="0.1.0", alias="APP_VERSION")
    environment: str = Field(default="development", alias="APP_ENV")
    health_show_environment: bool = Field(default=False, alias="HEALTH_SHOW_ENVIRONMENT")
    health_db_timeout_seconds: int = Field(default=3, alias="HEALTH_DB_TIMEOUT_SECONDS")
    health_protect_internal_endpoints: bool = Field(default=False, alias="HEALTH_PROTECT_INTERNAL_ENDPOINTS")
    health_internal_token: str = Field(repr=False, exclude=True, default="", alias="HEALTH_INTERNAL_TOKEN")
    health_storage_timeout_seconds: int = Field(default=5, alias="HEALTH_STORAGE_TIMEOUT_SECONDS")
    health_storage_check_write: bool = Field(default=False, alias="HEALTH_STORAGE_CHECK_WRITE")
    health_1c_cache_ttl_seconds: int = Field(default=30, alias="HEALTH_1C_CACHE_TTL_SECONDS")
    sentry_dsn: str = Field(repr=False, exclude=True, default="", alias="SENTRY_DSN")
    phone_otp_test_mode: bool = Field(default=False, alias="PHONE_OTP_TEST_MODE")

    model_config = SettingsConfigDict(env_file=".env", extra="ignore")


class ApiV1Prefix(BaseModel):
    prefix: str = "/v1"


class ApiPrefix(BaseModel):
    prefix: str = "/api"
    v1: ApiV1Prefix = ApiV1Prefix()


_db_env = {
    key: value for key, value in dotenv_values(".env").items()
    if key.startswith(("POSTGRES_", "PSQL_")) and value is not None
}


def _db_setting(key: str, default: str = "") -> str:
    return os.getenv(key, _db_env.get(key, default))


class DbSettings(BaseModel):
    url: str | PostgresDsn | None = Field(default=None, repr=False, exclude=True)
    test_url: str | PostgresDsn | None = Field(default=None, repr=False, exclude=True)
    echo: bool = False
    echo_pool: bool = False
    max_overflow: int = 10
    pool_size: int = 5
    naming_convention: dict[str, str] = {
        "ix": "ix_%(table_name)s_%(column_0_name)s",
        "uq": "uq_%(table_name)s_%(column_0_name)s",
        "ck": "ck_%(table_name)s_%(constraint_name)s",
        "fk": "fk_%(table_name)s_%(column_0_name)s_%(referred_table_name)s",
        "pk": "pk_%(table_name)s",
    }

    @staticmethod
    def _read_secret_or_env(
        secret_name: str,
        env_var_name: str,
        default: str = "",
    ) -> str:
        run_secret = Path("/run/secrets") / secret_name
        if secret_name and run_secret.exists() and run_secret.is_file():
            return run_secret.read_text().strip()
        return _db_setting(env_var_name, default)

    @classmethod
    def create_url(
        cls,
        user_secret_name: str,
        password_secret_name: str,
        db_name: Optional[str] = None,
    ) -> str:
        db = db_name or _db_setting("POSTGRES_DB", "postgres")
        user = cls._read_secret_or_env(user_secret_name, "POSTGRES_USER", "postgres")
        password = cls._read_secret_or_env(password_secret_name, "POSTGRES_PASSWORD")
        host = _db_setting("POSTGRES_HOST", "localhost")
        port = _db_setting("POSTGRES_PORT", "5432")
        return f"postgresql+asyncpg://{quote_plus(user)}:{quote_plus(password)}@{host}:{port}/{db}"

    @classmethod
    def create_test_url(
        cls,
        user_secret_name: str,
        password_secret_name: str,
    ) -> str:
        return cls.create_url(
            user_secret_name=user_secret_name,
            password_secret_name=password_secret_name,
            db_name="test_database",
        )

    def __init__(self, **kwargs):
        user_secret_name = _db_setting("PSQL_USER_SECRET_NAME", "")
        password_secret_name = _db_setting("PSQL_PASSWORD_SECRET_NAME", "")
        kwargs.setdefault(
            "url",
            type(self).create_url(
                user_secret_name=user_secret_name,
                password_secret_name=password_secret_name,
            ),
        )
        kwargs.setdefault(
            "test_url",
            type(self).create_test_url(
                user_secret_name=user_secret_name,
                password_secret_name=password_secret_name,
            ),
        )
        super().__init__(**kwargs)


class MiddlewareSettings(BaseModel):
    cors_origins: list[str] = Field(default_factory=lambda: ["http://localhost", "http://localhost:3000"])
    allow_credentials: bool = True
    allow_methods: list[str] = Field(
        default_factory=lambda: ["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
    )
    allow_headers: list[str] = Field(
        default_factory=lambda: ["Authorization", "Content-Type", "X-Telegram-Init-Data", "X-Store-ID", "Idempotency-Key"],
    )


class AuthSettings(BaseSettings):
    jwt_secret_key: str = Field(
        repr=False, exclude=True,
        min_length=1,
        alias="JWT_SECRET_KEY",
    )
    jwt_algorithm: str = Field(default="HS256", alias="JWT_ALGORITHM")
    access_token_expire_minutes: int = Field(
        default=60 * 24 * 30,
        alias="JWT_ACCESS_TOKEN_EXPIRE_MINUTES",
    )
    refresh_token_expire_minutes: int = Field(
        default=60 * 24 * 365,
        alias="JWT_REFRESH_TOKEN_EXPIRE_MINUTES",
    )
    refresh_rotation_enabled: bool = Field(default=True, alias="JWT_REFRESH_ROTATION_ENABLED")
    refresh_reuse_detection_enabled: bool = Field(default=True, alias="JWT_REFRESH_REUSE_DETECTION_ENABLED")
    refresh_rate_limit_per_minute: int = Field(default=20, alias="AUTH_REFRESH_RATE_LIMIT_PER_MINUTE")

    @field_validator("access_token_expire_minutes", mode="before")
    @classmethod
    def ensure_long_access_token_ttl(cls, value: object) -> int:
        if value is None:
            return 60 * 24 * 7
        try:
            return max(int(str(value)), 60 * 24 * 7)
        except Exception:
            return 60 * 24 * 7

    model_config = SettingsConfigDict(env_file=".env", extra="ignore")


class SmtpSettings(BaseModel):
    host: str = ""
    port: int = 587
    user: str = ""
    password: str = Field(default="", repr=False, exclude=True)
    from_email: str = ""


class EmailNotificationSettings(BaseSettings):
    enabled: bool = Field(default=False, alias="EMAIL_ENABLED")
    host: str = Field(default="", alias="EMAIL_HOST")
    port: int = Field(default=587, alias="EMAIL_PORT")
    username: str = Field(default="", alias="EMAIL_USERNAME")
    password: str = Field(repr=False, exclude=True, default="", alias="EMAIL_PASSWORD")
    from_email: str = Field(default="", alias="EMAIL_FROM")
    use_tls: bool = Field(default=True, alias="EMAIL_USE_TLS")

    model_config = SettingsConfigDict(env_file=".env", extra="ignore")


class StockAlertDeliverySettings(BaseSettings):
    enabled: bool = Field(default=True, alias="STOCK_ALERT_DELIVERY_ENABLED")
    poll_interval_seconds: int = Field(default=30, ge=1, alias="STOCK_ALERT_POLL_INTERVAL_SECONDS")
    batch_size: int = Field(default=20, ge=1, le=100, alias="STOCK_ALERT_BATCH_SIZE")

    model_config = SettingsConfigDict(env_file=".env", extra="ignore")


class SmsSettings(BaseSettings):
    enabled: bool = Field(default=False, alias="SMS_ENABLED")
    stock_alerts_enabled: bool = Field(default=False, alias="SMS_STOCK_ALERTS_ENABLED")
    api_id: str = Field(repr=False, exclude=True, default="", alias="SMS_RU_API_ID")
    sender: str = Field(default="", alias="SMS_RU_SENDER")
    api_url: str = Field(default="https://sms.ru/sms/send", alias="SMS_RU_API_URL")
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")


class TelegramSettings(BaseSettings):
    enabled: bool = Field(default=False, alias="TELEGRAM_ENABLED")
    bot_token: str = Field(repr=False, exclude=True, default="", alias="TELEGRAM_BOT_TOKEN")
    bot_username: str = Field(default="", alias="TELEGRAM_BOT_USERNAME")
    admin_chat_id: str = Field(default="", alias="TELEGRAM_ADMIN_CHAT_ID")

    model_config = SettingsConfigDict(env_file=".env", extra="ignore")


class WebSettings(BaseModel):
    jwt_secret: str = Field(default="", repr=False, exclude=True)
    jwt_expiry_hours: int = 72
    cabinet_base_url: str = ""


class RedisSettings(BaseSettings):
    url: str = Field(default="redis://localhost:6379/0", alias="REDIS_URL", repr=False, exclude=True)

    model_config = SettingsConfigDict(env_file=".env", extra="ignore")


class PasswordResetSettings(BaseSettings):
    token_ttl_seconds: int = Field(default=1800, alias="PASSWORD_RESET_TOKEN_TTL_SECONDS")
    frontend_url: str = Field(default="http://localhost:3000/reset-password", alias="PASSWORD_RESET_FRONTEND_URL")
    rate_limit_by_login: int = Field(default=3, alias="PASSWORD_RESET_RATE_LIMIT_BY_LOGIN")
    rate_limit_by_ip: int = Field(default=10, alias="PASSWORD_RESET_RATE_LIMIT_BY_IP")
    rate_limit_window_seconds: int = Field(default=3600, alias="PASSWORD_RESET_RATE_LIMIT_WINDOW_SECONDS")
    token_secret: str = Field(repr=False, exclude=True, min_length=1, alias="PASSWORD_RESET_TOKEN_SECRET")

    model_config = SettingsConfigDict(env_file=".env", extra="ignore")


class RegisterOtpSettings(BaseSettings):
    otp_ttl_seconds: int = Field(default=300, alias="REGISTER_OTP_TTL_SECONDS")
    rate_limit_by_phone: int = Field(default=10, alias="REGISTER_OTP_RATE_LIMIT_BY_PHONE")
    rate_limit_by_email: int = Field(default=10, alias="REGISTER_OTP_RATE_LIMIT_BY_EMAIL")
    rate_limit_by_ip: int = Field(default=50, alias="REGISTER_OTP_RATE_LIMIT_BY_IP")
    rate_limit_window_seconds: int = Field(default=600, alias="REGISTER_OTP_RATE_LIMIT_WINDOW_SECONDS")

    model_config = SettingsConfigDict(env_file=".env", extra="ignore")


class ChangePasswordSettings(BaseSettings):
    rate_limit_by_user: int = Field(default=5, alias="CHANGE_PASSWORD_RATE_LIMIT_BY_USER")
    rate_limit_by_ip: int = Field(default=10, alias="CHANGE_PASSWORD_RATE_LIMIT_BY_IP")
    rate_limit_window_seconds: int = Field(default=3600, alias="CHANGE_PASSWORD_RATE_LIMIT_WINDOW_SECONDS")
    failed_limit: int = Field(default=5, alias="CHANGE_PASSWORD_FAILED_LIMIT")
    failed_window_seconds: int = Field(default=900, alias="CHANGE_PASSWORD_FAILED_WINDOW_SECONDS")
    jwt_access_blacklist_enabled: bool = Field(default=False, alias="JWT_ACCESS_BLACKLIST_ENABLED")

    model_config = SettingsConfigDict(env_file=".env", extra="ignore")


class AuthMeSettings(BaseSettings):
    cache_ttl_seconds: int = Field(default=120, alias="AUTH_ME_CACHE_TTL_SECONDS")

    model_config = SettingsConfigDict(env_file=".env", extra="ignore")


class AdminAuthSettings(BaseSettings):
    login_failed_limit: int = Field(default=5, alias="ADMIN_LOGIN_FAILED_LIMIT")
    login_failed_window_seconds: int = Field(default=900, alias="ADMIN_LOGIN_FAILED_WINDOW_SECONDS")
    access_expire_minutes: int = Field(default=60 * 24 * 7, alias="JWT_ACCESS_EXPIRE_MINUTES")
    refresh_expire_days: int = Field(default=30, alias="JWT_REFRESH_EXPIRE_DAYS")
    me_cache_ttl_seconds: int = Field(default=120, alias="ADMIN_AUTH_ME_CACHE_TTL_SECONDS")

    @field_validator("access_expire_minutes", mode="before")
    @classmethod
    def ensure_long_admin_access_ttl(cls, value: object) -> int:
        if value is None:
            return 60 * 24 * 7
        try:
            return max(int(str(value)), 60 * 24 * 7)
        except Exception:
            return 60 * 24 * 7

    model_config = SettingsConfigDict(env_file=".env", extra="ignore")


class AdminDashboardSettings(BaseSettings):
    cache_ttl_seconds: int = Field(default=60, alias="ADMIN_DASHBOARD_CACHE_TTL_SECONDS")
    sales_cache_ttl_seconds: int = Field(default=300, alias="ADMIN_DASHBOARD_SALES_CACHE_TTL_SECONDS")
    low_stock_cache_ttl_seconds: int = Field(default=120, alias="ADMIN_DASHBOARD_LOW_STOCK_CACHE_TTL_SECONDS")

    model_config = SettingsConfigDict(env_file=".env", extra="ignore")


class AdminSettingsSettings(BaseSettings):
    cache_ttl_seconds: int = Field(default=600, alias="ADMIN_SETTINGS_CACHE_TTL_SECONDS")

    model_config = SettingsConfigDict(env_file=".env", extra="ignore")


class AdminUsersSettings(BaseSettings):
    list_cache_ttl_seconds: int = Field(default=60, alias="ADMIN_USERS_LIST_CACHE_TTL_SECONDS")
    detail_cache_ttl_seconds: int = Field(default=60, alias="ADMIN_USERS_DETAIL_CACHE_TTL_SECONDS")

    model_config = SettingsConfigDict(env_file=".env", extra="ignore")


class AdminStaffSettings(BaseSettings):
    list_cache_ttl_seconds: int = Field(default=120, alias="ADMIN_STAFF_LIST_CACHE_TTL_SECONDS")
    roles_cache_ttl_seconds: int = Field(default=300, alias="ADMIN_ROLES_CACHE_TTL_SECONDS")

    model_config = SettingsConfigDict(env_file=".env", extra="ignore")


class UserMeSettings(BaseSettings):
    cache_ttl_seconds: int = Field(default=120, alias="USER_ME_CACHE_TTL_SECONDS")

    model_config = SettingsConfigDict(env_file=".env", extra="ignore")


class UserDeleteSettings(BaseSettings):
    require_password: bool = Field(default=True, alias="USER_DELETE_REQUIRE_PASSWORD")
    anonymize: bool = Field(default=False, alias="USER_DELETE_ANONYMIZE")

    model_config = SettingsConfigDict(env_file=".env", extra="ignore")


class ProfileSummarySettings(BaseSettings):
    cache_ttl_seconds: int = Field(default=120, alias="PROFILE_SUMMARY_CACHE_TTL_SECONDS")

    model_config = SettingsConfigDict(env_file=".env", extra="ignore")


class ProfileAddressesSettings(BaseSettings):
    cache_ttl_seconds: int = Field(default=120, alias="PROFILE_ADDRESSES_CACHE_TTL_SECONDS")
    user_addresses_limit: int = Field(default=20, alias="USER_ADDRESSES_LIMIT")
    address_delete_soft: bool = Field(default=True, alias="ADDRESS_DELETE_SOFT")

    model_config = SettingsConfigDict(env_file=".env", extra="ignore")


class ProfileOrdersSettings(BaseSettings):
    cache_ttl_seconds: int = Field(default=60, alias="PROFILE_ORDERS_CACHE_TTL_SECONDS")

    model_config = SettingsConfigDict(env_file=".env", extra="ignore")


class CartSettings(BaseSettings):
    cache_ttl_seconds: int = Field(default=120, alias="CART_CACHE_TTL_SECONDS")
    summary_cache_ttl_seconds: int = Field(default=120, alias="CART_SUMMARY_CACHE_TTL_SECONDS")

    model_config = SettingsConfigDict(env_file=".env", extra="ignore")


class OrdersSettings(BaseSettings):
    number_prefix: str = Field(default="ORD", alias="ORDER_NUMBER_PREFIX")
    default_status: str = Field(default="new", alias="ORDER_DEFAULT_STATUS")
    online_payment_status: str = Field(default="pending_payment", alias="ORDER_ONLINE_PAYMENT_STATUS")
    admin_list_cache_ttl_seconds: int = Field(default=60, alias="ADMIN_ORDERS_LIST_CACHE_TTL_SECONDS")
    admin_detail_cache_ttl_seconds: int = Field(default=60, alias="ADMIN_ORDERS_DETAIL_CACHE_TTL_SECONDS")
    cancel_allowed_statuses_raw: str = Field(
        default="new,pending_payment,confirmed,awaiting_confirmation",
        alias="ORDER_CANCEL_ALLOWED_STATUSES",
    )
    repeat_add_available_partial_quantity: bool = Field(
        default=True,
        alias="ORDER_REPEAT_ADD_AVAILABLE_PARTIAL_QUANTITY",
    )

    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    @property
    def cancel_allowed_statuses(self) -> set[str]:
        return {status.strip() for status in self.cancel_allowed_statuses_raw.split(",") if status.strip()}


class OrdersMySettings(BaseSettings):
    cache_ttl_seconds: int = Field(default=60, alias="ORDERS_MY_CACHE_TTL_SECONDS")
    default_limit: int = Field(default=20, alias="ORDERS_MY_DEFAULT_LIMIT")
    max_limit: int = Field(default=100, alias="ORDERS_MY_MAX_LIMIT")

    model_config = SettingsConfigDict(env_file=".env", extra="ignore")


class OrderDetailSettings(BaseSettings):
    cache_ttl_seconds: int = Field(default=60, alias="ORDER_DETAIL_CACHE_TTL_SECONDS")

    model_config = SettingsConfigDict(env_file=".env", extra="ignore")


class OrderStatusSettings(BaseSettings):
    cache_ttl_seconds: int = Field(default=30, alias="ORDER_STATUS_CACHE_TTL_SECONDS")

    model_config = SettingsConfigDict(env_file=".env", extra="ignore")


class OneCSettings(BaseSettings):
    sync_enabled: bool = Field(default=True, alias="ONE_C_SYNC_ENABLED")
    api_url: str = Field(default="", alias="ONE_C_API_URL")
    api_token: str = Field(repr=False, exclude=True, default="", alias="ONE_C_API_TOKEN")
    sync_lock_ttl_seconds: int = Field(default=1800, alias="ONE_C_SYNC_LOCK_TTL_SECONDS")
    import_max_batch_size: int = Field(default=1000, alias="ONE_C_IMPORT_MAX_BATCH_SIZE")
    health_timeout_seconds: int = Field(default=5, alias="ONE_C_HEALTH_TIMEOUT_SECONDS")
    auto_availability_from_stock: bool = Field(default=True, alias="AUTO_AVAILABILITY_FROM_STOCK")
    import_images_enabled: bool = Field(default=True, alias="ONE_C_IMPORT_IMAGES_ENABLED")
    download_images: bool = Field(default=False, alias="ONE_C_DOWNLOAD_IMAGES")
    product_images_source: str = Field(default="1c", alias="PRODUCT_IMAGES_SOURCE")
    orders_pending_default_limit: int = Field(default=50, alias="ONE_C_ORDERS_PENDING_DEFAULT_LIMIT")
    orders_pending_max_limit: int = Field(default=200, alias="ONE_C_ORDERS_PENDING_MAX_LIMIT")
    external_order_id_required: bool = Field(default=True, alias="ONE_C_EXTERNAL_ORDER_ID_REQUIRED")
    checkout_validation_enabled: bool = Field(default=False, alias="ONE_C_CHECKOUT_VALIDATION_ENABLED")
    checkout_timeout_seconds: int = Field(default=8, ge=1, le=30, alias="ONE_C_CHECKOUT_TIMEOUT_SECONDS")

    model_config = SettingsConfigDict(env_file=".env", extra="ignore")


class PaymentsSettings(BaseSettings):
    tbank_mode: Literal["disabled", "sandbox", "demo", "live"] = Field(default="disabled", alias="TBANK_MODE")
    tbank_terminal_key: str = Field(default="", alias="TBANK_TERMINAL_KEY")
    tbank_password: str = Field(default="", repr=False, exclude=True, alias="TBANK_PASSWORD")
    tbank_capture_mode: Literal["manual", "automatic"] = Field(default="manual", alias="TBANK_CAPTURE_MODE")
    tbank_store_id: int | None = Field(default=None, gt=0, alias="TBANK_STORE_ID")
    auto_refund_enabled: bool = Field(default=False, alias="AUTO_REFUND_ENABLED")
    provider: str = Field(default="yookassa", alias="PAYMENT_PROVIDER")
    currency: str = Field(default="RUB", alias="PAYMENT_CURRENCY")
    return_url: str = Field(default="https://site.ru/payment/success", alias="PAYMENT_RETURN_URL")
    fail_url: str = Field(default="https://site.ru/payment/fail", alias="PAYMENT_FAIL_URL")
    webhook_url: str = Field(default="https://api.site.ru/api/payments/webhook", alias="PAYMENT_WEBHOOK_URL")
    provider_shop_id: str = Field(default="", alias="PAYMENT_PROVIDER_SHOP_ID")
    provider_secret_key: str = Field(repr=False, exclude=True, default="", alias="PAYMENT_PROVIDER_SECRET_KEY")
    detail_cache_ttl_seconds: int = Field(default=30, alias="PAYMENT_DETAIL_CACHE_TTL_SECONDS")
    status_sync_enabled: bool = Field(default=False, alias="PAYMENT_STATUS_SYNC_ENABLED")
    capture_mode: str = Field(default="automatic", alias="PAYMENT_CAPTURE_MODE")
    provider_webhook_secret: str = Field(repr=False, exclude=True, default="", alias="PAYMENT_PROVIDER_WEBHOOK_SECRET")
    webhook_verify_signature: bool = Field(default=True, alias="PAYMENT_WEBHOOK_VERIFY_SIGNATURE")
    robokassa_merchant_login: str = Field(default="", alias="ROBOKASSA_MERCHANT_LOGIN")
    robokassa_password_1: str = Field(repr=False, exclude=True, default="", alias="ROBOKASSA_PASSWORD_1")
    robokassa_password_2: str = Field(repr=False, exclude=True, default="", alias="ROBOKASSA_PASSWORD_2")
    robokassa_is_test: bool = Field(default=False, alias="ROBOKASSA_IS_TEST")
    robokassa_hash_algorithm: Literal["md5", "sha256", "sha512"] = Field(default="md5", alias="ROBOKASSA_HASH_ALGORITHM")
    webhook_max_body_bytes: int = Field(default=65536, ge=1024, le=1048576, alias="PAYMENT_WEBHOOK_MAX_BODY_BYTES")

    model_config = SettingsConfigDict(env_file=".env", extra="ignore")


class CategoriesSettings(BaseSettings):
    cache_ttl_seconds: int = Field(default=600, alias="CATEGORIES_LIST_CACHE_TTL_SECONDS")
    admin_list_cache_ttl_seconds: int = Field(default=120, alias="ADMIN_CATEGORIES_LIST_CACHE_TTL_SECONDS")
    tree_cache_ttl_seconds: int = Field(default=600, alias="CATEGORIES_TREE_CACHE_TTL_SECONDS")
    tree_max_depth_default: int = Field(default=3, alias="CATEGORIES_TREE_MAX_DEPTH_DEFAULT")
    detail_cache_ttl_seconds: int = Field(default=600, alias="CATEGORY_DETAIL_CACHE_TTL_SECONDS")
    slug_cache_ttl_seconds: int = Field(default=600, alias="CATEGORY_SLUG_CACHE_TTL_SECONDS")

    model_config = SettingsConfigDict(env_file=".env", extra="ignore")


class ProductsSettings(BaseSettings):
    list_cache_ttl_seconds: int = Field(default=120, alias="PRODUCTS_LIST_CACHE_TTL_SECONDS")
    admin_list_cache_ttl_seconds: int = Field(default=60, alias="ADMIN_PRODUCTS_LIST_CACHE_TTL_SECONDS")
    admin_detail_cache_ttl_seconds: int = Field(default=120, alias="ADMIN_PRODUCTS_DETAIL_CACHE_TTL_SECONDS")
    detail_cache_ttl_seconds: int = Field(default=180, alias="PRODUCT_DETAIL_CACHE_TTL_SECONDS")
    slug_cache_ttl_seconds: int = Field(default=180, alias="PRODUCT_SLUG_CACHE_TTL_SECONDS")
    search_cache_ttl_seconds: int = Field(default=60, alias="PRODUCT_SEARCH_CACHE_TTL_SECONDS")
    search_min_query_length: int = Field(default=2, alias="PRODUCT_SEARCH_MIN_QUERY_LENGTH")
    search_max_query_length: int = Field(default=100, alias="PRODUCT_SEARCH_MAX_QUERY_LENGTH")
    popular_cache_ttl_seconds: int = Field(default=600, alias="PRODUCT_POPULAR_CACHE_TTL_SECONDS")
    popular_default_limit: int = Field(default=12, alias="PRODUCT_POPULAR_DEFAULT_LIMIT")
    discounted_cache_ttl_seconds: int = Field(default=120, alias="PRODUCT_DISCOUNTED_CACHE_TTL_SECONDS")
    new_cache_ttl_seconds: int = Field(default=600, alias="PRODUCT_NEW_CACHE_TTL_SECONDS")
    new_default_limit: int = Field(default=12, alias="PRODUCT_NEW_DEFAULT_LIMIT")
    new_default_days: int = Field(default=30, alias="PRODUCT_NEW_DEFAULT_DAYS")
    similar_cache_ttl_seconds: int = Field(default=600, alias="PRODUCT_SIMILAR_CACHE_TTL_SECONDS")
    similar_default_limit: int = Field(default=8, alias="PRODUCT_SIMILAR_DEFAULT_LIMIT")
    list_default_limit: int = Field(default=24, alias="PRODUCTS_LIST_DEFAULT_LIMIT")
    list_max_limit: int = Field(default=100, alias="PRODUCTS_LIST_MAX_LIMIT")
    piece_stock_integer_required: bool = Field(default=True, alias="PRODUCT_PIECE_STOCK_INTEGER_REQUIRED")

    model_config = SettingsConfigDict(env_file=".env", extra="ignore")


class DeliveryOptionsSettings(BaseSettings):
    cache_ttl_seconds: int = Field(default=600, alias="DELIVERY_OPTIONS_CACHE_TTL_SECONDS")

    model_config = SettingsConfigDict(env_file=".env", extra="ignore")


class DeliveryCalculateSettings(BaseSettings):
    cache_ttl_seconds: int = Field(default=120, alias="DELIVERY_CALCULATE_CACHE_TTL_SECONDS")

    model_config = SettingsConfigDict(env_file=".env", extra="ignore")


class DeliveryPickupPointsSettings(BaseSettings):
    brouter_url: str = Field(default="", alias="STORE_BROUTER_URL")
    list_cache_ttl_seconds: int = Field(default=600, alias="DELIVERY_PICKUP_POINTS_CACHE_TTL_SECONDS")
    detail_cache_ttl_seconds: int = Field(default=600, alias="DELIVERY_PICKUP_POINT_CACHE_TTL_SECONDS")

    model_config = SettingsConfigDict(env_file=".env", extra="ignore")


class DeliveryTimeSlotsSettings(BaseSettings):
    cache_ttl_seconds: int = Field(default=120, alias="DELIVERY_TIME_SLOTS_CACHE_TTL_SECONDS")

    model_config = SettingsConfigDict(env_file=".env", extra="ignore")


class AdminDeliverySettings(BaseSettings):
    settings_cache_ttl_seconds: int = Field(default=600, alias="ADMIN_DELIVERY_SETTINGS_CACHE_TTL_SECONDS")
    zones_cache_ttl_seconds: int = Field(default=300, alias="ADMIN_DELIVERY_ZONES_CACHE_TTL_SECONDS")
    pickup_points_cache_ttl_seconds: int = Field(default=300, alias="ADMIN_DELIVERY_PICKUP_POINTS_CACHE_TTL_SECONDS")
    supported_currencies_raw: str = Field(default="RUB", alias="SUPPORTED_CURRENCIES")

    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    @property
    def supported_currencies(self) -> set[str]:
        return {currency.strip().upper() for currency in self.supported_currencies_raw.split(",") if currency.strip()}


class DiscountsSettings(BaseSettings):
    active_cache_ttl_seconds: int = Field(default=120, alias="DISCOUNTS_ACTIVE_CACHE_TTL_SECONDS")
    products_cache_ttl_seconds: int = Field(default=120, alias="DISCOUNT_PRODUCTS_CACHE_TTL_SECONDS")
    admin_list_cache_ttl_seconds: int = Field(default=60, alias="ADMIN_DISCOUNTS_LIST_CACHE_TTL_SECONDS")
    admin_detail_cache_ttl_seconds: int = Field(default=120, alias="ADMIN_DISCOUNTS_DETAIL_CACHE_TTL_SECONDS")

    model_config = SettingsConfigDict(env_file=".env", extra="ignore")


class PromoCodesSettings(BaseSettings):
    admin_list_cache_ttl_seconds: int = Field(default=60, alias="ADMIN_PROMO_CODES_LIST_CACHE_TTL_SECONDS")
    admin_detail_cache_ttl_seconds: int = Field(default=120, alias="ADMIN_PROMO_CODES_DETAIL_CACHE_TTL_SECONDS")

    model_config = SettingsConfigDict(env_file=".env", extra="ignore")


class FavoritesSettings(BaseSettings):
    cache_ttl_seconds: int = Field(default=120, alias="FAVORITES_CACHE_TTL_SECONDS")

    model_config = SettingsConfigDict(env_file=".env", extra="ignore")


class NotificationsSettings(BaseSettings):
    cache_ttl_seconds: int = Field(default=60, alias="NOTIFICATIONS_CACHE_TTL_SECONDS")
    default_limit: int = Field(default=20, alias="NOTIFICATIONS_DEFAULT_LIMIT")
    max_limit: int = Field(default=100, alias="NOTIFICATIONS_MAX_LIMIT")

    model_config = SettingsConfigDict(env_file=".env", extra="ignore")


class MediaSettings(BaseSettings):
    storage: str = Field(default="local", validation_alias=AliasChoices("MEDIA_STORAGE", "storage"))
    root: Path = Field(default=Path("/app/media"), validation_alias=AliasChoices("MEDIA_ROOT", "root"))
    url: str = Field(default="/media", validation_alias=AliasChoices("MEDIA_URL", "url"))
    max_image_size_mb: int = Field(default=5, validation_alias=AliasChoices("MEDIA_MAX_IMAGE_SIZE_MB", "max_image_size_mb"))
    allowed_image_types: str = Field(
        default="image/jpeg,image/png,image/webp",
        validation_alias=AliasChoices("MEDIA_ALLOWED_IMAGE_TYPES", "allowed_image_types"),
    )
    allowed_image_extensions: str = Field(
        default=".jpg,.jpeg,.png,.webp",
        validation_alias=AliasChoices("MEDIA_ALLOWED_IMAGE_EXTENSIONS", "allowed_image_extensions"),
    )
    base_url: str = Field(default="", validation_alias=AliasChoices("MEDIA_BASE_URL", "base_url"))
    storage_access_key: str = Field(repr=False, exclude=True, default="", validation_alias=AliasChoices("S3_ACCESS_KEY_ID", "STORAGE_ACCESS_KEY", "storage_access_key", "s3_access_key"))
    storage_secret_key: str = Field(repr=False, exclude=True, default="", validation_alias=AliasChoices("S3_SECRET_ACCESS_KEY", "STORAGE_SECRET_KEY", "storage_secret_key", "s3_secret_key"))
    storage_bucket: str = Field(default="", validation_alias=AliasChoices("S3_BUCKET_NAME", "STORAGE_BUCKET", "storage_bucket", "s3_bucket"))
    storage_region: str = Field(default="ru-central1", validation_alias=AliasChoices("S3_REGION_NAME", "STORAGE_REGION", "storage_region", "s3_region"))
    s3_endpoint_url: str = Field(default="", validation_alias=AliasChoices("S3_ENDPOINT_URL", "s3_endpoint_url"))
    s3_public_url: str = Field(default="", validation_alias=AliasChoices("S3_PUBLIC_URL", "s3_public_url"))
    s3_use_ssl: bool = Field(default=True, validation_alias=AliasChoices("S3_USE_SSL", "s3_use_ssl"))
    s3_verify_ssl: bool = Field(default=True, validation_alias=AliasChoices("S3_VERIFY_SSL", "s3_verify_ssl"))
    detail_cache_ttl_seconds: int = Field(default=300, validation_alias=AliasChoices("UPLOAD_DETAIL_CACHE_TTL_SECONDS", "detail_cache_ttl_seconds"))

    @property
    def effective_bucket(self) -> str:
        return self.storage_bucket

    @property
    def effective_access_key(self) -> str:
        return self.storage_access_key

    @property
    def effective_secret_key(self) -> str:
        return self.storage_secret_key

    @property
    def effective_region(self) -> str:
        return self.storage_region or "ru-central1"

    @property
    def is_s3_enabled(self) -> bool:
        return self.storage.lower() in ("s3", "minio", "external")

    @property
    def allowed_image_type_set(self) -> set[str]:
        return {item.strip() for item in self.allowed_image_types.split(",") if item.strip()}

    @property
    def allowed_image_extension_set(self) -> set[str]:
        return {item.strip().lower() for item in self.allowed_image_extensions.split(",") if item.strip()}

    model_config = SettingsConfigDict(env_file=".env", extra="ignore", populate_by_name=True)


class FcmSettings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")
    credentials_file: str = Field(default="", alias="GOOGLE_APPLICATION_CREDENTIALS", repr=False, exclude=True)
    project_id: str = Field(default="", alias="FCM_PROJECT_ID", pattern=r"^[a-z0-9-]*$")
    media_origin: str = Field(default="", alias="PUSH_MEDIA_ORIGIN", pattern=r"^(https://[a-zA-Z0-9.-]+)?$")


class WebPushSettings(BaseSettings):
    allowed_endpoint_hosts: str = Field(
        default="fcm.googleapis.com,android.googleapis.com,*.push.services.mozilla.com,*.push.apple.com,*.notify.windows.com",
        alias="WEB_PUSH_ALLOWED_ENDPOINT_HOSTS",
    )
    request_timeout_seconds: float = Field(default=10, gt=0, le=60, alias="WEB_PUSH_REQUEST_TIMEOUT_SECONDS")
    enabled: bool = Field(default=True, alias="WEB_PUSH_ENABLED")
    vapid_public_key: str = Field(
        default="",
        alias="VAPID_PUBLIC_KEY",
    )
    vapid_private_key: str = Field(
        repr=False, exclude=True,
        default="",
        alias="VAPID_PRIVATE_KEY",
    )
    vapid_claims_email: str = Field(
        default="mailto:support@grocerystore.local",
        alias="VAPID_CLAIMS_EMAIL",
    )

    model_config = SettingsConfigDict(env_file=".env", extra="ignore")


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=(".env.example", ".env"),
        case_sensitive=False,
        env_nested_delimiter="__",
        env_prefix="FASTAPI_CFG__",
        extra="ignore",
    )
    run: RunConfig = RunConfig()
    address_search: AddressSearchSettings = AddressSearchSettings()
    app: AppSettings = AppSettings()
    names: ProjectName = ProjectName()
    api: ApiPrefix = ApiPrefix()
    db: DbSettings = DbSettings()
    auth: AuthSettings = AuthSettings()
    middleware: MiddlewareSettings = MiddlewareSettings()
    smtp: SmtpSettings = SmtpSettings()
    email_notifications: EmailNotificationSettings = EmailNotificationSettings()
    telegram: TelegramSettings = TelegramSettings()
    sms: SmsSettings = SmsSettings()
    stock_alert_delivery: StockAlertDeliverySettings = StockAlertDeliverySettings()
    fcm: FcmSettings = FcmSettings()
    web_push: WebPushSettings = WebPushSettings()
    web: WebSettings = WebSettings()
    redis: RedisSettings = RedisSettings()
    password_reset: PasswordResetSettings = PasswordResetSettings()
    register_otp: RegisterOtpSettings = RegisterOtpSettings()
    change_password: ChangePasswordSettings = ChangePasswordSettings()
    auth_me: AuthMeSettings = AuthMeSettings()
    admin_auth: AdminAuthSettings = AdminAuthSettings()
    admin_dashboard: AdminDashboardSettings = AdminDashboardSettings()
    admin_settings: AdminSettingsSettings = AdminSettingsSettings()
    admin_users: AdminUsersSettings = AdminUsersSettings()
    admin_staff: AdminStaffSettings = AdminStaffSettings()
    user_me: UserMeSettings = UserMeSettings()
    user_delete: UserDeleteSettings = UserDeleteSettings()
    profile_summary: ProfileSummarySettings = ProfileSummarySettings()
    profile_addresses: ProfileAddressesSettings = ProfileAddressesSettings()
    profile_orders: ProfileOrdersSettings = ProfileOrdersSettings()
    cart: CartSettings = CartSettings()
    orders: OrdersSettings = OrdersSettings()
    orders_my: OrdersMySettings = OrdersMySettings()
    order_detail: OrderDetailSettings = OrderDetailSettings()
    order_status: OrderStatusSettings = OrderStatusSettings()
    one_c: OneCSettings = OneCSettings()
    payments: PaymentsSettings = PaymentsSettings()
    categories: CategoriesSettings = CategoriesSettings()
    products: ProductsSettings = ProductsSettings()
    delivery_options: DeliveryOptionsSettings = DeliveryOptionsSettings()
    delivery_calculate: DeliveryCalculateSettings = DeliveryCalculateSettings()
    delivery_pickup_points: DeliveryPickupPointsSettings = DeliveryPickupPointsSettings()
    delivery_time_slots: DeliveryTimeSlotsSettings = DeliveryTimeSlotsSettings()
    admin_delivery: AdminDeliverySettings = AdminDeliverySettings()
    discounts: DiscountsSettings = DiscountsSettings()
    promo_codes: PromoCodesSettings = PromoCodesSettings()
    favorites: FavoritesSettings = FavoritesSettings()
    notifications: NotificationsSettings = NotificationsSettings()
    media: MediaSettings = MediaSettings()

    @property
    def tz(self) -> tzinfo:
        return ZoneInfo("Europe/Moscow")


settings = Settings()
