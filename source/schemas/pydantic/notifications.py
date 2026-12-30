from pydantic import model_validator
import re
from datetime import datetime
from typing import ClassVar

from pydantic import BaseModel, ConfigDict, EmailStr, Field, TypeAdapter, ValidationError, computed_field, field_validator
from source.schemas.pydantic.constraints import PaginationPage


_EMAIL_ADDRESS_ADAPTER = TypeAdapter(EmailStr)


class NotificationQueryParams(BaseModel):
    unread_only: bool = False
    type: str | None = Field(default=None, max_length=50)
    page: PaginationPage = Field(default=1, ge=1)
    limit: int = Field(default=20, ge=1, le=100)

    @field_validator("type", mode="before")
    @classmethod
    def normalize_type(cls, value: str | None) -> str | None:
        if not isinstance(value, str):
            return value
        normalized_value = value.strip()
        return normalized_value or None

    @computed_field
    @property
    def offset(self) -> int:
        return (self.page - 1) * self.limit


class NotificationResponse(BaseModel):
    id: int
    order_id: int | None = None
    type: str
    title: str
    message: str
    image_url: str | None = None
    is_read: bool
    read_at: datetime | None = None
    created_at: datetime


class NotificationListResponse(BaseModel):
    items: list[NotificationResponse]
    total: int
    unread_count: int
    page: int
    limit: int
    pages: int


class AdminNotificationSettingsResponse(BaseModel):
    email_enabled: bool
    email_from: str | None = None
    email_sender_name: str
    telegram_enabled: bool
    telegram_admin_chat_id: str | None = None
    notify_admin_new_order: bool
    notify_admin_payment_error: bool
    notify_admin_1c_error: bool
    notify_customer_order_created: bool
    notify_customer_order_status: bool
    notify_customer_payment: bool
    notify_customer_delivery: bool
    admin_order_sound_enabled: bool = True
    admin_order_sound_volume: float = Field(default=1.0, ge=0, le=1)
    updated_at: datetime


class AdminNotificationSettingsUpdateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    expected_updated_at: datetime | None = None
    email_enabled: bool | None = None
    email_from: str | None = Field(default=None, max_length=255)
    email_sender_name: str | None = Field(default=None, min_length=1, max_length=255)
    telegram_enabled: bool | None = None
    telegram_admin_chat_id: str | None = Field(default=None, min_length=1, max_length=100)
    notify_admin_new_order: bool | None = None
    notify_admin_payment_error: bool | None = None
    notify_admin_1c_error: bool | None = None
    notify_customer_order_created: bool | None = None
    notify_customer_order_status: bool | None = None
    notify_customer_payment: bool | None = None
    notify_customer_delivery: bool | None = None
    admin_order_sound_enabled: bool | None = None
    admin_order_sound_volume: float | None = Field(default=None, ge=0, le=1)

    @field_validator("email_sender_name", "telegram_admin_chat_id", mode="before")
    @classmethod
    def normalize_optional_string(cls, value: str | None) -> str | None:
        if not isinstance(value, str):
            return value
        return " ".join(value.strip().split())

    @field_validator("email_from", mode="before")
    @classmethod
    def validate_email_from(cls, value: str | None) -> str | None:
        if not isinstance(value, str):
            return value
        normalized_value = value.strip()
        if normalized_value.lower().endswith(".local"):
            if not re.fullmatch(r"[^@\s]+@(?:[A-Za-z0-9-]+\.)+local", normalized_value, re.IGNORECASE):
                raise ValueError("Email отправителя должен быть корректным адресом")
            return normalized_value
        try:
            return str(_EMAIL_ADDRESS_ADAPTER.validate_python(normalized_value))
        except ValidationError as error:
            raise ValueError("Email отправителя должен быть корректным адресом") from error

    @model_validator(mode="after")
    def reject_null_required_fields(self) -> "AdminNotificationSettingsUpdateRequest":
        for field in ('email_enabled', 'email_sender_name', 'telegram_enabled', 'notify_admin_new_order', 'notify_admin_payment_error', 'notify_admin_1c_error', 'notify_customer_order_created', 'notify_customer_order_status', 'notify_customer_payment', 'notify_customer_delivery', 'admin_order_sound_enabled', 'admin_order_sound_volume'):
            if field in self.model_fields_set and getattr(self, field) is None:
                raise ValueError(f"{field} не может быть null")
        return self


class TestEmailRequest(BaseModel):
    __test__: ClassVar[bool] = False

    email: EmailStr
    subject: str | None = Field(default=None, max_length=255)
    message: str | None = Field(default=None, max_length=1000)

    @field_validator("subject", "message", mode="before")
    @classmethod
    def normalize_optional_string(cls, value: str | None) -> str | None:
        if not isinstance(value, str):
            return value
        normalized_value = " ".join(value.strip().split())
        return normalized_value or None

class AdminTestEmailRequest(TestEmailRequest):
    model_config = ConfigDict(extra="forbid")


class AdminTestTelegramRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    chat_id: str | None = Field(default=None, min_length=1, max_length=100)
    message: str | None = Field(default=None, max_length=1000)

    @field_validator("chat_id", "message", mode="before")
    @classmethod
    def normalize_optional_string(cls, value: str | None) -> str | None:
        if not isinstance(value, str):
            return value
        return " ".join(value.strip().split())


class TestTelegramRequest(BaseModel):
    __test__: ClassVar[bool] = False

    chat_id: str | None = Field(default=None, max_length=100)
    message: str | None = Field(default=None, max_length=1000)

    @field_validator("chat_id", "message", mode="before")
    @classmethod
    def normalize_optional_string(cls, value: str | None) -> str | None:
        if not isinstance(value, str):
            return value
        normalized_value = " ".join(value.strip().split())
        return normalized_value or None


class MessageResponse(BaseModel):
    message: str
    email: EmailStr | None = None
    chat_id: str | None = None
