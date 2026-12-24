from sqlalchemy import JSON, Boolean, String
from sqlalchemy.orm import Mapped, mapped_column

from source.db.models.base import Base
from source.db.models.mixins.create_update import CreateUpdateMixin
from source.db.models.mixins.id_int_pk import IdBigIntPkMixin


class StoreSettings(IdBigIntPkMixin, CreateUpdateMixin, Base):
    __tablename__ = "store_settings"

    mobile_home: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    customer_auth: Mapped[dict | None] = mapped_column(JSON)
    registration_verification_methods: Mapped[list[str]] = mapped_column(
        JSON, default=lambda: ["email"], server_default='["email"]', nullable=False,
    )
    phone_verification_method: Mapped[str] = mapped_column(String(8), default="sms", server_default="sms", nullable=False)
    shop_name: Mapped[str] = mapped_column(String(255), default="Супермаркет", server_default="Супермаркет", nullable=False)
    legal_name: Mapped[str | None] = mapped_column(String(255), nullable=True)
    inn: Mapped[str | None] = mapped_column(String(12), nullable=True)
    ogrn: Mapped[str | None] = mapped_column(String(15), nullable=True)
    phone: Mapped[str | None] = mapped_column(String(32), nullable=True)
    whatsapp_phone: Mapped[str | None] = mapped_column(String(32), nullable=True)
    email: Mapped[str | None] = mapped_column(String(255), nullable=True)
    address: Mapped[str | None] = mapped_column(String(500), nullable=True)
    working_hours: Mapped[str | None] = mapped_column(String(255), nullable=True)
    schedule: Mapped[list[dict] | None] = mapped_column(JSON, nullable=True)
    online_payment_enabled: Mapped[bool] = mapped_column(Boolean, default=True, server_default="true", nullable=False)
    pay_on_delivery_enabled: Mapped[bool] = mapped_column(Boolean, default=True, server_default="true", nullable=False)
    maintenance_mode: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false", nullable=False)
    promo_codes_enabled: Mapped[bool] = mapped_column(Boolean, default=True, server_default="true", nullable=False)
    referral_program_enabled: Mapped[bool] = mapped_column(Boolean, default=True, server_default="true", nullable=False)
    loyalty_program_enabled: Mapped[bool] = mapped_column(Boolean, default=True, server_default="true", nullable=False)
    privacy_policy_url: Mapped[str | None] = mapped_column(String(500), default="/privacy", server_default="/privacy")
    user_agreement_url: Mapped[str | None] = mapped_column(String(500), default="/offer", server_default="/offer")
    personal_data_consent_url: Mapped[str | None] = mapped_column(String(500), default="/personal-data-consent", server_default="/personal-data-consent")
    payment_provider: Mapped[str] = mapped_column(String(32), default="yookassa", server_default="yookassa", nullable=False)
    robokassa_merchant_login: Mapped[str | None] = mapped_column(String(255), nullable=True)
    robokassa_password_1: Mapped[str | None] = mapped_column(String(255), nullable=True)
    robokassa_password_2: Mapped[str | None] = mapped_column(String(255), nullable=True)
    robokassa_is_test: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false", nullable=False)
    yookassa_shop_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    yookassa_secret_key: Mapped[str | None] = mapped_column(String(255), nullable=True)
