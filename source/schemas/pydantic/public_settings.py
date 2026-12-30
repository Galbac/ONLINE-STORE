from decimal import Decimal

from pydantic import Field
from source.schemas.pydantic.settings import MobileHomeSettings, CustomerAuthSettings, customer_auth_settings, DayScheduleItem, LegalDocumentLinks, PhoneMethod, RegistrationMethod


class PublicStoreSettingsResponse(LegalDocumentLinks):
    mobile_home: MobileHomeSettings = Field(default_factory=MobileHomeSettings)
    shop_name: str
    customer_auth: CustomerAuthSettings = Field(default_factory=customer_auth_settings)
    phone_verification_method: PhoneMethod = "sms"
    registration_verification_methods: list[RegistrationMethod] = ["email"]
    legal_name: str | None = None
    inn: str | None = None
    ogrn: str | None = None
    phone: str | None = None
    whatsapp_phone: str | None = None
    email: str | None = None
    address: str | None = None
    working_hours: str | None = None
    schedule: list[DayScheduleItem] | None = None
    is_open_now: bool = True
    current_status_text: str | None = None
    default_city: str | None = None
    min_order_amount: Decimal | None = Field(default=None, description="Общий минимум заказа после скидок, до расчёта зоны доставки")
    online_payment_enabled: bool = True
    pay_on_delivery_enabled: bool = True
    maintenance_mode: bool = False
    promo_codes_enabled: bool = True
    app_coupons_enabled: bool = False
    referral_program_enabled: bool = True
    loyalty_program_enabled: bool = True
