import re
from datetime import datetime
from decimal import Decimal
from typing import Annotated, Literal, get_args
from urllib.parse import parse_qs, urlsplit

from pydantic import BaseModel, ConfigDict, Field, computed_field, field_validator, model_validator

from source.schemas.pydantic.constraints import DatabaseId, MoneyAmount
from source.utils.schedule import DAY_NAMES
from source.utils.user_profile import validate_email, validate_phone


PhoneMethod = Literal["sms", "call"]
RegistrationMethod = Literal["email", "sms", "call"]


AuthChannel = Literal["website", "app"]
LoginMethod = Literal["email_password", "phone_password", "email", "sms", "call"]
ProfileField = Literal["name", "surname", "patronymic", "birth_date", "city", "email", "password"]


class ChannelAuthSettings(BaseModel):
    model_config = ConfigDict(extra="forbid")

    registration: list[RegistrationMethod]
    login: list[LoginMethod] = Field(min_length=1)
    recovery: list[RegistrationMethod]
    required_fields: list[ProfileField]

    @model_validator(mode="after")
    def check_methods(self):
        for values in (self.registration, self.login, self.recovery, self.required_fields):
            if len(set(values)) != len(values):
                raise ValueError("Не повторяйте способы входа и поля")
        # A verified phone challenge is shared by sign-in and first-time registration.
        for method in self.login:
            if method in ("sms", "call") and method not in self.registration:
                self.registration.append(method)
        if not self.registration:
            raise ValueError("Выберите способ регистрации")
        if not self.recovery and any(method.endswith("_password") for method in self.login):
            raise ValueError("Для входа с паролем выберите способ восстановления")
        passwords = "password" in self.required_fields
        for method in self.registration:
            can_login = ("email" in self.login if method == "email" else bool({"sms", "call"} & set(self.login)))
            if passwords and ("phone_password" in self.login or (
                "email_password" in self.login and (method == "email" or "email" in self.required_fields)
            )):
                can_login = True
            if not can_login:
                raise ValueError("Включите вход по подтверждённому контакту или сделайте пароль обязательным")
        return self


class CustomerAuthSettings(BaseModel):
    model_config = ConfigDict(extra="forbid")
    website: ChannelAuthSettings
    app: ChannelAuthSettings


def customer_auth_settings(store=None) -> CustomerAuthSettings:
    if isinstance(getattr(store, "customer_auth", None), dict):
        return CustomerAuthSettings.model_validate(store.customer_auth)
    methods = getattr(store, "registration_verification_methods", None) or ["email"]
    defaults = ChannelAuthSettings(
        registration=methods, login=["phone_password", "email_password", *methods],
        recovery=list(dict.fromkeys(["email", *methods])), required_fields=["name", "surname", "city"],
    )
    return CustomerAuthSettings(website=defaults, app=defaults.model_copy(deep=True))


class DayScheduleItem(BaseModel):
    day: int = Field(ge=1, le=7)
    day_name: str
    is_day_off: bool = False
    open_time: str | None = None
    close_time: str | None = None


class DayScheduleUpdateItem(BaseModel):
    day: int = Field(ge=1, le=7)
    day_name: str | None = None
    is_day_off: bool = False
    open_time: str | None = None
    close_time: str | None = None

    @model_validator(mode="after")
    def validate_times(self) -> "DayScheduleUpdateItem":
        if not self.day_name and self.day in DAY_NAMES:
            self.day_name = DAY_NAMES[self.day]
        if self.is_day_off:
            self.open_time = None
            self.close_time = None
        else:
            if not self.open_time:
                self.open_time = "08:00"
            if not self.close_time:
                self.close_time = "22:00"
            self.open_time = self.open_time.strip()
            self.close_time = self.close_time.strip()
            for t_val, t_name in ((self.open_time, "open_time"), (self.close_time, "close_time")):
                parts = t_val.split(":")
                if len(parts) != 2 or not parts[0].isdigit() or not parts[1].isdigit():
                    raise ValueError(f"{t_name} must be in HH:MM format")
                h, m = int(parts[0]), int(parts[1])
                max_hour = 23 if t_name == "open_time" else 24
                if not (0 <= h <= max_hour and 0 <= m <= 59) or (h == 24 and m != 0):
                    raise ValueError(f"{t_name} has invalid hour or minute")
                setattr(self, t_name, f"{h:02d}:{m:02d}")
            if self.close_time <= self.open_time:
                raise ValueError("Время закрытия должно быть позже времени открытия")
        return self


class LegalDocumentLinks(BaseModel):
    @computed_field
    @property
    def privacy_policy_url(self) -> str:
        return "/privacy"

    @computed_field
    @property
    def user_agreement_url(self) -> str:
        return "/offer"

    @computed_field
    @property
    def personal_data_consent_url(self) -> str:
        return "/personal-data-consent"


HomeSection = Literal["shortcuts", "account", "stories", "collections", "discounts", "feed", "popular", "catalog"]
CartShelf = Literal["off", "discounts", "popular"]
AccountTile = Literal["loyalty", "favorites", "orders", "coupons"]


class MobileHomeSettings(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True, strict=True)

    app_store_url: str | None = Field(default=None, max_length=2048)
    google_play_url: str | None = Field(default=None, max_length=2048)
    show_banner: bool = True
    store_map_enabled: bool = False
    nearby_stores_enabled: bool = False
    store_routes_enabled: bool = True
    story_seconds: int = Field(default=12, ge=3, le=60)
    account_tiles: list[AccountTile] = Field(
        default_factory=lambda: ["loyalty", "favorites", "orders"], min_length=1, max_length=3,
    )
    support_topics: list[Annotated[str, Field(min_length=2, max_length=60)]] = Field(
        default_factory=lambda: ["Качество продуктов", "Обслуживание", "Цены и акции", "Возврат покупки", "Доставка заказа", "Другое"],
        min_length=1, max_length=12,
    )
    sections: list[HomeSection] = Field(
        default_factory=lambda: ["shortcuts", "account", "stories", "collections", "discounts", "feed", "popular", "catalog"],
        min_length=1, max_length=8,
    )
    collection_ids: list[DatabaseId] = Field(default_factory=list, max_length=24)
    collections_title: str = Field(default="Подборки", min_length=1, max_length=40)
    discounts_title: str = Field(default="Выгодная полка", min_length=1, max_length=40)
    popular_title: str = Field(default="Популярное", min_length=1, max_length=40)
    shelf_limit: int = Field(default=12, ge=1, le=24)
    cart_shelf: CartShelf = "popular"
    empty_cart_shelf: CartShelf = "discounts"
    cart_shelf_title: str = Field(default="Может быть интересно", min_length=1, max_length=40)
    empty_cart_shelf_title: str = Field(default="Выгодно сегодня", min_length=1, max_length=40)

    @field_validator("app_store_url", "google_play_url")
    @classmethod
    def validate_store_link(cls, value: str | None, info) -> str | None:
        if not value:
            return None
        apple = info.field_name == "app_store_url"
        host = "apps.apple.com" if apple else "play.google.com"
        if re.search(r"[\\\s\x00-\x1f\x7f]", value) or not value.lower().startswith(f"https://{host}/"):
            raise ValueError(f"Укажите HTTPS-ссылку на приложение с сайта {host}")
        url = urlsplit(value)
        if apple:
            if not re.fullmatch(r"/(?:[a-zA-Z]{2}/)?app/(?:[^/]+/)?id[1-9][0-9]*/?", url.path):
                raise ValueError("Скопируйте ссылку на страницу приложения в App Store")
        else:
            ids = parse_qs(url.query, keep_blank_values=True).get("id", [])
            if (url.path.rstrip("/") != "/store/apps/details" or len(ids) != 1
                    or not re.fullmatch(r"[a-zA-Z][\w]*(?:\.[a-zA-Z][\w]*)+", ids[0], re.ASCII)):
                raise ValueError("Скопируйте ссылку на страницу приложения в Google Play")
        return value

    @field_validator("cart_shelf", "empty_cart_shelf", mode="before")
    @classmethod
    def check_cart_shelf(cls, value: object) -> object:
        if value not in get_args(CartShelf):
            raise ValueError("Выберите популярные товары, товары со скидкой или скройте подборку")
        return value

    @model_validator(mode="after")
    def unique_items(self) -> "MobileHomeSettings":
        if len(set(self.account_tiles)) != len(self.account_tiles):
            raise ValueError("Кнопки профиля не должны повторяться")
        if len({s.casefold() for s in self.support_topics}) != len(self.support_topics):
            raise ValueError("Темы обращений не должны повторяться")
        if len(set(self.sections)) != len(self.sections):
            raise ValueError("Разделы витрины не должны повторяться")
        if len(set(self.collection_ids)) != len(self.collection_ids):
            raise ValueError("Выберите каждую категорию только один раз")
        return self


def mobile_home_settings(store) -> MobileHomeSettings:
    return MobileHomeSettings.model_validate(getattr(store, "mobile_home", None) or {})


class AdminSettingsResponse(LegalDocumentLinks):
    mobile_home: MobileHomeSettings = Field(default_factory=MobileHomeSettings)
    promo_codes_enabled: bool = True
    loyalty_program_enabled: bool = True
    customer_auth: CustomerAuthSettings = Field(default_factory=customer_auth_settings)
    legal_name: str | None = None
    inn: str | None = None
    ogrn: str | None = None
    registration_verification_methods: list[RegistrationMethod] = Field(default_factory=lambda: ["email"])
    phone_verification_method: PhoneMethod = "sms"
    shop_name: str
    phone: str | None = None
    whatsapp_phone: str | None = None
    email: str | None = None
    address: str | None = None
    working_hours: str | None = None
    schedule: list[DayScheduleItem] | None = None
    is_open_now: bool = True
    current_status_text: str | None = None
    default_city: str | None = None
    currency: str
    delivery_enabled: bool
    pickup_enabled: bool
    online_payment_enabled: bool
    pay_on_delivery_enabled: bool
    min_order_amount: Decimal
    maintenance_mode: bool
    payment_provider: str = "yookassa"
    tbank_configured: bool = False
    tbank_mode: str = "disabled"
    tbank_capture_mode: str = "manual"
    robokassa_merchant_login: str | None = None
    robokassa_password_1_configured: bool = False
    robokassa_password_2_configured: bool = False
    robokassa_is_test: bool = False
    robokassa_test_forced: bool = False
    yookassa_shop_id: str | None = None
    yookassa_secret_key_configured: bool = False
    updated_at: datetime | None = None


class AdminSettingsUpdateRequest(BaseModel):
    expected_updated_at: datetime | None = None
    mobile_home: MobileHomeSettings = Field(default_factory=MobileHomeSettings)
    promo_codes_enabled: bool = Field(default=True, strict=True)
    loyalty_program_enabled: bool = Field(default=True, strict=True)
    customer_auth: CustomerAuthSettings = Field(default_factory=customer_auth_settings)
    model_config = ConfigDict(extra="forbid")

    legal_name: str | None = Field(default=None, max_length=255)
    inn: str | None = Field(default=None, pattern=r"^[0-9]{10}([0-9]{2})?$")
    ogrn: str | None = Field(default=None, pattern=r"^[0-9]{13}([0-9]{2})?$")
    registration_verification_methods: list[RegistrationMethod] = Field(
        default_factory=lambda: ["email"], min_length=1, max_length=3,
    )
    phone_verification_method: PhoneMethod = "sms"
    shop_name: str | None = Field(default=None, min_length=1, max_length=255)
    phone: str | None = Field(default=None, max_length=32)
    whatsapp_phone: str | None = Field(default=None, max_length=32)
    email: str | None = Field(default=None, max_length=255)
    address: str | None = Field(default=None, max_length=500)
    working_hours: str | None = Field(default=None, max_length=255)
    schedule: list[DayScheduleUpdateItem] | None = None
    default_city: str | None = Field(default=None, max_length=100)
    currency: str | None = Field(default=None, min_length=3, max_length=3)
    delivery_enabled: bool | None = None
    pickup_enabled: bool | None = None
    online_payment_enabled: bool | None = None
    pay_on_delivery_enabled: bool | None = None
    min_order_amount: MoneyAmount | None = None
    maintenance_mode: bool | None = None
    payment_provider: str | None = Field(default=None, max_length=32)
    robokassa_merchant_login: str | None = Field(default=None, max_length=255)
    robokassa_password_1: str | None = Field(default=None, max_length=255)
    robokassa_password_2: str | None = Field(default=None, max_length=255)
    robokassa_is_test: bool | None = None
    yookassa_shop_id: str | None = Field(default=None, max_length=255)
    yookassa_secret_key: str | None = Field(default=None, max_length=255)

    @field_validator("registration_verification_methods")
    @classmethod
    def validate_registration_methods(cls, methods: list[RegistrationMethod]) -> list[RegistrationMethod]:
        if len(set(methods)) != len(methods):
            raise ValueError("Способы подтверждения регистрации не должны повторяться")
        return methods

    @model_validator(mode="after")
    def normalize_and_validate(self) -> "AdminSettingsUpdateRequest":
        for field in (
            "shop_name",
            "phone",
            "whatsapp_phone",
            "email",
            "address",
            "working_hours",
            "default_city",
            "currency",
            "robokassa_merchant_login",
            "robokassa_password_1",
            "robokassa_password_2",
            "yookassa_shop_id",
            "yookassa_secret_key",
        ):
            value = getattr(self, field)
            if value is not None:
                value = value.strip()
                setattr(self, field, value or None)
        if self.payment_provider is not None:
            self.payment_provider = self.payment_provider.strip().lower()
            if self.payment_provider not in ("yookassa", "robokassa", "tbank"):
                raise ValueError("payment_provider должен быть 'yookassa', 'robokassa' или 'tbank'")
        for field, label in (
            ("shop_name", "Название магазина"),
            ("currency", "Валюта"),
            ("payment_provider", "Платёжная система"),
            ("robokassa_is_test", "Тестовый режим Robokassa"),
            ("delivery_enabled", "Доставка"),
            ("pickup_enabled", "Самовывоз"),
            ("online_payment_enabled", "Онлайн-оплата"),
            ("pay_on_delivery_enabled", "Оплата при получении"),
            ("min_order_amount", "Минимальная сумма заказа"),
            ("maintenance_mode", "Технические работы"),
        ):
            if field in self.model_fields_set and getattr(self, field) is None:
                raise ValueError(f"Поле «{label}» не может быть пустым")
        if self.email is not None:
            self.email = validate_email(self.email)
        if self.phone is not None:
            self.phone = validate_phone(self.phone)
        if self.whatsapp_phone is not None:
            number = re.sub(r"[\s()-]", "", self.whatsapp_phone)
            if re.fullmatch(r"\+?[1-9][0-9]{6,14}", number) is None:
                raise ValueError("Укажите номер WhatsApp с кодом страны")
            self.whatsapp_phone = "+" + number.lstrip("+")
        if self.currency is not None:
            self.currency = self.currency.upper()
            if self.currency != "RUB":
                raise ValueError("Неподдерживаемая валюта")
        if self.min_order_amount is not None and self.min_order_amount < 0:
            raise ValueError("min_order_amount не может быть отрицательным")
        if self.schedule is not None:
            days = [item.day for item in self.schedule]
            if len(days) != len(set(days)):
                raise ValueError("Дни недели в расписании не должны повторяться")
        return self
