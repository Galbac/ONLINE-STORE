from datetime import date, datetime

from decimal import Decimal

from pydantic import BaseModel, ConfigDict, EmailStr, Field, computed_field, field_validator, model_validator

from source.schemas.pydantic.customer_access import ProfileEmailConfirmation
from source.schemas.pydantic.settings import PhoneMethod
from source.schemas.pydantic.constraints import PaginationPage
from source.db.models.choises.enum import UserRole
from source.utils.user_profile import normalize_email, validate_phone


class UserMeUpdateRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")

    name: str | None = Field(default=None, min_length=2, max_length=100)
    surname: str | None = Field(default=None, min_length=1, max_length=100)
    city: str | None = Field(default=None, min_length=1, max_length=100)
    phone: str | None = Field(default=None, min_length=5, max_length=32)
    email: EmailStr | None = None
    email_confirmation: ProfileEmailConfirmation | None = None
    marketing_consent: bool | None = None

    @field_validator("name", "surname", "city", "phone", mode="before")
    @classmethod
    def strip_string(cls, value: str | None) -> str | None:
        if isinstance(value, str):
            return value.strip()
        return value

    @field_validator("phone")
    @classmethod
    def validate_phone(cls, value: str | None) -> str | None:
        if value is None:
            return value
        return validate_phone(value)

    @field_validator("email")
    @classmethod
    def normalize_email(cls, value: EmailStr | None) -> str | None:
        if value is None:
            return value
        return normalize_email(value)

    @model_validator(mode="after")
    def reject_null_required_fields(self) -> "UserMeUpdateRequest":
        if self.email_confirmation and not self.email:
            raise ValueError("Укажите подтверждаемый адрес почты")
        for field in ('name', 'phone', 'marketing_consent'):
            if field in self.model_fields_set and getattr(self, field) is None:
                raise ValueError(f"{field} не может быть null")
        return self


class PhoneChallengeResponse(BaseModel):
    message: str
    verification_method: PhoneMethod
    call_phone: str | None = None
    backup_call_phone: str | None = None


class PhoneVerifyOtpRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    otp_code: str = Field(min_length=4, max_length=10)
    allow_pending: bool = False

    @field_validator("otp_code", mode="before")
    @classmethod
    def normalize_code(cls, value: str) -> str:
        if isinstance(value, str):
            return value.strip()
        return value


class MarketingConsentUpdateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    marketing_consent: bool


class UserMeDeleteRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    password: str | None = Field(default=None, min_length=1)
    confirmation_ticket: str | None = Field(default=None, pattern=r"^[a-zA-Z0-9_-]{32,64}$")
    confirm: bool


class UserMeResponse(BaseModel):
    has_password: bool = True
    is_email_verified: bool = False
    surname: str | None = None
    patronymic: str | None = None
    birth_date: date | None = None
    city: str | None = None
    id: int
    name: str
    phone: str
    email: EmailStr | None
    role: UserRole
    is_active: bool
    is_verified: bool = False
    is_phone_verified: bool = False
    phone_verified_at: datetime | None = None
    agreed_to_privacy: bool = True
    agreed_to_privacy_at: datetime | None = None
    marketing_consent: bool = False
    marketing_consent_at: datetime | None = None
    created_at: datetime
    updated_at: datetime


class AdminUserListQueryParams(BaseModel):
    page: PaginationPage = Field(default=1, ge=1)
    limit: int = Field(default=50, ge=1, le=100)
    q: str | None = Field(default=None, min_length=1, max_length=100)
    is_active: bool | None = None
    is_blocked: bool | None = None
    is_deleted: bool | None = None
    date_from: date | None = None
    date_to: date | None = None

    @field_validator("q", mode="before")
    @classmethod
    def normalize_q(cls, value: str | None) -> str | None:
        if value is None:
            return value
        normalized_value = " ".join(value.strip().split())
        return normalized_value or None

    @model_validator(mode="after")
    def validate_dates(self) -> "AdminUserListQueryParams":
        if self.date_from is not None and self.date_to is not None and self.date_from > self.date_to:
            raise ValueError("Начальная дата (date_from) должна быть меньше или равна конечной дате (date_to)")
        return self

    @computed_field
    @property
    def offset(self) -> int:
        return (self.page - 1) * self.limit


class AdminUserListItemResponse(BaseModel):
    id: int
    name: str
    phone: str
    email: EmailStr | None
    is_active: bool
    is_blocked: bool
    agreed_to_privacy: bool = True
    marketing_consent: bool = False
    orders_count: int
    total_spent: Decimal = Field(description="Оплаченная стоимость покупок за вычетом успешных возвратов; неоплаченные заказы исключены")
    created_at: datetime


class AdminUserListResponse(BaseModel):
    items: list[AdminUserListItemResponse]
    total: int
    page: int
    limit: int
    pages: int

    @classmethod
    def build(
        cls,
        *,
        items: list[AdminUserListItemResponse],
        total: int,
        page: int,
        limit: int,
    ) -> "AdminUserListResponse":
        return cls(
            items=items,
            total=total,
            page=page,
            limit=limit,
            pages=(total + limit - 1) // limit if total else 0,
        )


class AdminUserAddressResponse(BaseModel):
    id: int
    title: str | None = None
    city: str
    street: str
    house: str
    building: str | None = None
    apartment: str | None = None
    entrance: str | None = None
    floor: str | None = None
    intercom: str | None = None
    comment: str | None = None
    is_default: bool
    created_at: datetime


class AdminUserOrderShortResponse(BaseModel):
    id: int
    order_number: str
    status: str
    payment_status: str | None = None
    delivery_type: str | None = None
    final_price: Decimal
    items_count: int = 0
    created_at: datetime


class AdminUserDetailResponse(BaseModel):
    id: int
    name: str
    phone: str
    email: EmailStr | None
    is_active: bool
    is_blocked: bool
    is_deleted: bool
    orders_count: int
    total_spent: Decimal = Field(description="Оплаченная стоимость покупок за вычетом успешных возвратов; неоплаченные заказы исключены")
    addresses: list[AdminUserAddressResponse]
    recent_orders: list[AdminUserOrderShortResponse]
    created_at: datetime


class AdminUserUpdateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str | None = Field(default=None, min_length=2, max_length=100)
    phone: str | None = Field(default=None, min_length=5, max_length=32)
    email: EmailStr | None = None
    is_active: bool | None = None

    @field_validator("name", "phone", mode="before")
    @classmethod
    def strip_string(cls, value: str | None) -> str | None:
        if isinstance(value, str):
            return value.strip()
        return value

    @field_validator("phone")
    @classmethod
    def validate_phone(cls, value: str | None) -> str | None:
        if value is None:
            return value
        return validate_phone(value)

    @field_validator("email")
    @classmethod
    def normalize_email(cls, value: EmailStr | None) -> str | None:
        if value is None:
            return value
        return normalize_email(value)

    @model_validator(mode="after")
    def reject_null_required_fields(self) -> "AdminUserUpdateRequest":
        for field in ('name', 'phone', 'is_active'):
            if field in self.model_fields_set and getattr(self, field) is None:
                raise ValueError(f"{field} не может быть null")
        return self


class AdminUserUpdateResponse(BaseModel):
    id: int
    name: str
    phone: str
    email: EmailStr | None
    is_active: bool
    updated_at: datetime


class AdminUserBlockRequest(BaseModel):
    reason: str = Field(default="Заблокирован администратором", min_length=1, max_length=500)
    revoke_sessions: bool = True

    @field_validator("reason", mode="before")
    @classmethod
    def normalize_reason(cls, value: str | None) -> str:
        if not isinstance(value, str):
            raise ValueError("Причина блокировки должна быть строкой")
        if not value or not value.strip():
            return "Заблокирован администратором"
        return " ".join(value.strip().split())


class AdminUserBlockResponse(BaseModel):
    message: str
    user_id: int
    is_blocked: bool


class AdminUserUnblockRequest(BaseModel):
    reason: str = Field(default="Разблокирован администратором", min_length=1, max_length=500)

    @field_validator("reason", mode="before")
    @classmethod
    def normalize_reason(cls, value: str | None) -> str:
        if not isinstance(value, str):
            raise ValueError("Причина разблокировки должна быть строкой")
        if not value or not value.strip():
            return "Разблокирован администратором"
        return " ".join(value.strip().split())


class AdminUserOrdersQueryParams(BaseModel):
    page: PaginationPage = Field(default=1, ge=1)
    limit: int = Field(default=20, ge=1, le=100)
    status: str | None = Field(default=None, max_length=50)
    payment_status: str | None = Field(default=None, max_length=50)
    date_from: date | None = None
    date_to: date | None = None

    @field_validator("status", "payment_status", mode="before")
    @classmethod
    def normalize_string(cls, value: str | None) -> str | None:
        if value is None:
            return value
        normalized_value = value.strip()
        return normalized_value or None

    @model_validator(mode="after")
    def validate_dates(self) -> "AdminUserOrdersQueryParams":
        if self.date_from is not None and self.date_to is not None and self.date_from > self.date_to:
            raise ValueError("Начальная дата (date_from) должна быть меньше или равна конечной дате (date_to)")
        return self

    @computed_field
    @property
    def offset(self) -> int:
        return (self.page - 1) * self.limit


class AdminUserOrdersResponse(BaseModel):
    items: list[AdminUserOrderShortResponse]
    total: int
    page: int
    limit: int
    pages: int

    @classmethod
    def build(
        cls,
        *,
        items: list[AdminUserOrderShortResponse],
        total: int,
        page: int,
        limit: int,
    ) -> "AdminUserOrdersResponse":
        return cls(
            items=items,
            total=total,
            page=page,
            limit=limit,
            pages=(total + limit - 1) // limit if total else 0,
        )
