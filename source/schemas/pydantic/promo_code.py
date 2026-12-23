from datetime import date, datetime
from decimal import Decimal
from math import ceil
from typing import Literal

from pydantic import BaseModel, Field, computed_field, field_validator, model_validator

from source.config.settings import settings
from source.schemas.pydantic.constraints import DatabaseId, MoneyAmount, PaginationPage
from source.schemas.pydantic.cart import CartResponse


AdminPromoCodeDiscountType = Literal["percent", "fixed_amount"]


def normalize_discount_type_value(value: str | None) -> str | None:
    if value == "fixed":
        return "fixed_amount"
    return value


class MessageResponse(BaseModel):
    message: str


class AdminPromoCodeListQueryParams(BaseModel):
    page: PaginationPage = Field(default=1, ge=1)
    limit: int = Field(default=50, ge=1, le=100)
    q: str | None = Field(default=None, min_length=1, max_length=100)
    is_active: bool | None = None
    discount_type: AdminPromoCodeDiscountType | None = None
    date_from: date | None = None
    date_to: date | None = None

    @field_validator("discount_type", mode="before")
    @classmethod
    def normalize_discount_type(cls, value: str | None) -> str | None:
        return normalize_discount_type_value(value)

    @field_validator("q", mode="before")
    @classmethod
    def normalize_q(cls, value: str | None) -> str | None:
        if value is None:
            return value
        normalized_value = " ".join(value.strip().split())
        return normalized_value or None

    @model_validator(mode="after")
    def validate_dates(self) -> "AdminPromoCodeListQueryParams":
        if self.date_from is not None and self.date_to is not None and self.date_from > self.date_to:
            raise ValueError("Начальная дата (date_from) должна быть меньше или равна конечной дате (date_to)")
        return self

    @computed_field
    @property
    def offset(self) -> int:
        return (self.page - 1) * self.limit


class AdminPromoCodeListItemResponse(BaseModel):
    show_in_app: bool = False
    id: int
    code: str
    name: str | None = None
    discount_type: str
    discount_value: Decimal
    min_order_amount: Decimal | None = None
    usage_limit: int | None = None
    usage_count: int
    user_usage_limit: int | None = None
    is_active: bool
    starts_at: datetime | None = None
    ends_at: datetime | None = None


class AdminPromoCodeListResponse(BaseModel):
    items: list[AdminPromoCodeListItemResponse]
    total: int
    page: int
    limit: int
    pages: int

    @classmethod
    def build(
        cls,
        *,
        items: list[AdminPromoCodeListItemResponse],
        total: int,
        page: int,
        limit: int,
    ) -> "AdminPromoCodeListResponse":
        return cls(
            items=items,
            total=total,
            page=page,
            limit=limit,
            pages=ceil(total / limit) if total else 0,
        )


class AdminPromoCodeCreateRequest(BaseModel):
    show_in_app: bool = Field(default=False, strict=True)
    code: str = Field(min_length=2, max_length=50)
    name: str = Field(min_length=1, max_length=255)
    description: str | None = Field(default=None, max_length=1000)
    discount_type: AdminPromoCodeDiscountType
    discount_value: MoneyAmount = Field(gt=0)
    min_order_amount: MoneyAmount | None = Field(default=None, ge=0)
    max_discount_amount: MoneyAmount | None = Field(default=None, ge=0)
    usage_limit: int | None = Field(default=None, ge=1)
    user_usage_limit: int | None = Field(default=None, ge=1)
    starts_at: datetime | None = Field(default=None, description="Без часового пояса используется Europe/Moscow")
    ends_at: datetime | None = Field(default=None, description="Без часового пояса используется Europe/Moscow")
    is_active: bool = True
    product_ids: list[DatabaseId] = Field(default_factory=list)
    category_ids: list[DatabaseId] = Field(default_factory=list)

    @field_validator("starts_at", "ends_at")
    @classmethod
    def normalize_date_timezone(cls, value: datetime | None) -> datetime | None:
        if value is not None and value.tzinfo is None:
            return value.replace(tzinfo=settings.tz)
        return value

    @field_validator("discount_type", mode="before")
    @classmethod
    def normalize_discount_type(cls, value: str) -> str:
        return normalize_discount_type_value(value) or value

    @field_validator("code", mode="before")
    @classmethod
    def normalize_code(cls, value: str) -> str:
        if isinstance(value, str):
            return value.strip().upper()
        return value

    @field_validator("name", mode="before")
    @classmethod
    def normalize_name(cls, value: str) -> str:
        if isinstance(value, str):
            return " ".join(value.strip().split())
        return value

    @field_validator("description", mode="before")
    @classmethod
    def normalize_description(cls, value: str | None) -> str | None:
        if value is None:
            return value
        if isinstance(value, str):
            normalized_value = value.strip()
            return normalized_value or None
        return value

    @field_validator("product_ids", "category_ids")
    @classmethod
    def validate_ids(cls, value: list[int]) -> list[int]:
        unique_ids = list(dict.fromkeys(value))
        if any(item_id <= 0 for item_id in unique_ids):
            raise ValueError("Идентификаторы (id) должны быть положительными числами")
        return unique_ids

    @model_validator(mode="after")
    def validate_promo_code(self) -> "AdminPromoCodeCreateRequest":
        if self.discount_type == "percent" and not Decimal("1") <= self.discount_value <= Decimal("100"):
            raise ValueError("Размер процентной скидки должен быть от 1 до 100")
        if self.starts_at is not None and self.ends_at is not None and self.starts_at >= self.ends_at:
            raise ValueError("Дата начала должна быть строго раньше даты окончания")
        return self


class AdminPromoCodeUpdateRequest(BaseModel):
    show_in_app: bool = Field(default=False, strict=True)
    code: str | None = Field(default=None, min_length=2, max_length=50)
    name: str | None = Field(default=None, min_length=1, max_length=255)
    description: str | None = Field(default=None, max_length=1000)
    discount_type: AdminPromoCodeDiscountType | None = None
    discount_value: MoneyAmount | None = Field(default=None, gt=0)
    min_order_amount: MoneyAmount | None = Field(default=None, ge=0)
    max_discount_amount: MoneyAmount | None = Field(default=None, ge=0)
    usage_limit: int | None = Field(default=None, ge=1)
    user_usage_limit: int | None = Field(default=None, ge=1)
    starts_at: datetime | None = Field(default=None, description="Без часового пояса используется Europe/Moscow")
    ends_at: datetime | None = Field(default=None, description="Без часового пояса используется Europe/Moscow")
    is_active: bool | None = None
    product_ids: list[DatabaseId] | None = None
    category_ids: list[DatabaseId] | None = None

    @field_validator("starts_at", "ends_at")
    @classmethod
    def normalize_date_timezone(cls, value: datetime | None) -> datetime | None:
        if value is not None and value.tzinfo is None:
            return value.replace(tzinfo=settings.tz)
        return value

    @field_validator("discount_type", mode="before")
    @classmethod
    def normalize_discount_type(cls, value: str | None) -> str | None:
        return normalize_discount_type_value(value)

    @field_validator("code", mode="before")
    @classmethod
    def normalize_code(cls, value: str | None) -> str | None:
        if isinstance(value, str):
            return value.strip().upper()
        return value

    @field_validator("name", mode="before")
    @classmethod
    def normalize_name(cls, value: str | None) -> str | None:
        if isinstance(value, str):
            return " ".join(value.strip().split())
        return value

    @field_validator("description", mode="before")
    @classmethod
    def normalize_description(cls, value: str | None) -> str | None:
        if value is None:
            return value
        if isinstance(value, str):
            normalized_value = value.strip()
            return normalized_value or None
        return value

    @field_validator("product_ids", "category_ids")
    @classmethod
    def validate_ids(cls, value: list[int] | None) -> list[int] | None:
        if value is None:
            return value
        unique_ids = list(dict.fromkeys(value))
        if any(item_id <= 0 for item_id in unique_ids):
            raise ValueError("Идентификаторы (id) должны быть положительными числами")
        return unique_ids

    @model_validator(mode="after")
    def validate_promo_code(self) -> "AdminPromoCodeUpdateRequest":
        if self.discount_type == "percent" and self.discount_value is not None:
            if not Decimal("1") <= self.discount_value <= Decimal("100"):
                raise ValueError("Размер процентной скидки должен быть от 1 до 100")
        if self.starts_at is not None and self.ends_at is not None and self.starts_at >= self.ends_at:
            raise ValueError("Дата начала должна быть строго раньше даты окончания")
        return self

    @model_validator(mode="after")
    def reject_null_required_fields(self) -> "AdminPromoCodeUpdateRequest":
        for field in ('code', 'discount_type', 'discount_value', 'is_active'):
            if field in self.model_fields_set and getattr(self, field) is None:
                raise ValueError(f"{field} не может быть null")
        return self


class AdminPromoCodeProductResponse(BaseModel):
    id: int
    name: str
    price: Decimal


class AdminPromoCodeCategoryResponse(BaseModel):
    id: int
    name: str


class AdminPromoCodeDetailResponse(BaseModel):
    show_in_app: bool = False
    id: int
    code: str
    name: str | None = None
    description: str | None = None
    discount_type: str
    discount_value: Decimal
    min_order_amount: Decimal | None = None
    max_discount_amount: Decimal | None = None
    usage_limit: int | None = None
    usage_count: int = 0
    user_usage_limit: int | None = None
    starts_at: datetime | None = None
    ends_at: datetime | None = None
    is_active: bool
    updated_at: datetime | None = None
    products: list[AdminPromoCodeProductResponse] = Field(default_factory=list)
    categories: list[AdminPromoCodeCategoryResponse] = Field(default_factory=list)


class AppCoupon(BaseModel):
    code: str
    name: str | None
    description: str | None
    discount_type: str
    discount_value: Decimal
    min_order_amount: Decimal | None
    max_discount_amount: Decimal | None
    ends_at: datetime | None
    allow_discounted_products: bool
    products: list[str]
    categories: list[str]


class AppCouponPage(BaseModel):
    items: list[AppCoupon]
    page: int
    limit: int
    total: int
    pages: int


class PromoCodeCheckRequest(BaseModel):
    code: str = Field(min_length=2, max_length=50)
    cart_total: MoneyAmount | None = Field(default=None, ge=0)

    @field_validator("code", mode="before")
    @classmethod
    def normalize_code(cls, value: str) -> str:
        if not isinstance(value, str):
            return value
        return value.strip().upper()


class PromoCodeCheckResponse(BaseModel):
    valid: bool
    code: str
    discount_type: str | None = None
    discount_value: Decimal | None = None
    discount_amount: Decimal | None = None
    min_order_amount: Decimal | None = None
    amount_left: Decimal | None = None
    message: str


class PromoCodeApplyRequest(BaseModel):
    code: str = Field(min_length=2, max_length=50)

    @field_validator("code", mode="before")
    @classmethod
    def normalize_code(cls, value: str) -> str:
        if not isinstance(value, str):
            return value
        return value.strip().upper()


class PromoCodeApplyResponse(BaseModel):
    message: str
    cart: CartResponse
