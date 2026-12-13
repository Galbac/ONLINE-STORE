from datetime import date, datetime
from decimal import Decimal
from math import ceil
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, computed_field, field_validator, model_validator

from source.config.settings import settings
from source.schemas.pydantic.constraints import DatabaseId, MoneyAmount, PaginationOffset, PaginationPage
from source.schemas.pydantic.product import ProductShortResponse


DiscountType = Literal["product", "category", "cart"]
DiscountValueType = Literal["percent", "fixed_price", "fixed_amount"]
DiscountProductsSort = Literal["discount_desc", "price_asc", "price_desc", "newest"]


def normalize_discount_type_value(value: str | None) -> str | None:
    if value == "fixed":
        return "fixed_amount"
    return value


class MessageResponse(BaseModel):
    message: str


class AdminDiscountStatusResponse(BaseModel):
    id: int
    is_active: bool
    message: str


class ActiveDiscountsQueryParams(BaseModel):
    limit: int = Field(default=20, ge=1, le=100)
    offset: PaginationOffset = Field(default=0, ge=0)
    type: DiscountType | None = None
    only_with_products: bool = True


class DiscountShortResponse(BaseModel):
    id: int
    name: str
    type: str
    discount_type: str
    discount_value: Decimal
    starts_at: datetime | None = None
    ends_at: datetime | None = None
    is_active: bool


class ActiveDiscountsResponse(BaseModel):
    items: list[DiscountShortResponse]
    total: int
    limit: int
    offset: int


class DiscountProductsQueryParams(BaseModel):
    page: PaginationPage = Field(default=1, ge=1)
    limit: int = Field(default=24, ge=1, le=100)
    category_id: DatabaseId | None = Field(default=None, ge=1)
    in_stock: bool = True
    store_id: DatabaseId | None = Field(default=None, ge=1)
    sort: DiscountProductsSort = "discount_desc"

    @property
    def offset(self) -> int:
        return (self.page - 1) * self.limit


class DiscountProductsResponse(BaseModel):
    items: list[ProductShortResponse]
    total: int
    page: int
    limit: int
    pages: int

    @classmethod
    def build(
        cls,
        *,
        items: list[ProductShortResponse],
        total: int,
        page: int,
        limit: int,
    ) -> "DiscountProductsResponse":
        return cls(
            items=items,
            total=total,
            page=page,
            limit=limit,
            pages=ceil(total / limit) if total else 0,
        )


class AdminDiscountListQueryParams(BaseModel):
    page: PaginationPage = Field(default=1, ge=1)
    limit: int = Field(default=50, ge=1, le=100)
    q: str | None = Field(default=None, min_length=1, max_length=100)
    type: DiscountType | None = None
    discount_type: DiscountValueType | None = None
    is_active: bool | None = None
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
    def validate_dates(self) -> "AdminDiscountListQueryParams":
        if self.date_from is not None and self.date_to is not None and self.date_from > self.date_to:
            raise ValueError("Начальная дата (date_from) должна быть меньше или равна конечной дате (date_to)")
        return self

    @computed_field
    @property
    def offset(self) -> int:
        return (self.page - 1) * self.limit


class AdminDiscountListItemResponse(BaseModel):
    id: int
    name: str
    type: str
    discount_type: str
    discount_value: Decimal
    is_active: bool
    starts_at: datetime | None = None
    ends_at: datetime | None = None
    created_at: datetime


class AdminDiscountListResponse(BaseModel):
    items: list[AdminDiscountListItemResponse]
    total: int
    page: int
    limit: int
    pages: int

    @classmethod
    def build(
        cls,
        *,
        items: list[AdminDiscountListItemResponse],
        total: int,
        page: int,
        limit: int,
    ) -> "AdminDiscountListResponse":
        return cls(
            items=items,
            total=total,
            page=page,
            limit=limit,
            pages=(total + limit - 1) // limit if total else 0,
        )


class AdminDiscountProductResponse(BaseModel):
    id: int
    name: str
    price: Decimal


class AdminDiscountCategoryResponse(BaseModel):
    id: int
    name: str


class AdminDiscountCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=255)
    type: DiscountType
    product_ids: list[DatabaseId] | None = None
    category_ids: list[DatabaseId] | None = None
    discount_type: DiscountValueType
    discount_value: MoneyAmount = Field(gt=0)
    starts_at: datetime | None = Field(default=None, description="Без часового пояса используется Europe/Moscow")
    ends_at: datetime | None = Field(default=None, description="Без часового пояса используется Europe/Moscow")
    is_active: bool = True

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

    @field_validator("name", mode="before")
    @classmethod
    def normalize_name(cls, value: str) -> str:
        if isinstance(value, str):
            return " ".join(value.strip().split())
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
    def validate_discount(self) -> "AdminDiscountCreateRequest":
        if self.ends_at is not None and self.starts_at is not None and self.starts_at >= self.ends_at:
            raise ValueError("Дата начала должна быть строго раньше даты окончания")
        if self.type == "product" and not self.product_ids:
            raise ValueError("Необходимо выбрать хотя бы один товар")
        if self.type == "category" and not self.category_ids:
            raise ValueError("Необходимо выбрать хотя бы одну категорию")
        if self.product_ids and self.category_ids:
            raise ValueError("Выберите либо товары, либо категории")
        if self.type == "cart" and (self.product_ids or self.category_ids):
            raise ValueError("Скидка на корзину не должна содержать привязанные товары или категории")
        if self.discount_type == "percent" and not Decimal("1") <= self.discount_value <= Decimal("100"):
            raise ValueError("Размер процентной скидки должен быть от 1 до 100")
        return self


class AdminDiscountUpdateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str | None = Field(default=None, min_length=1, max_length=255)
    product_ids: list[DatabaseId] | None = None
    category_ids: list[DatabaseId] | None = None
    discount_type: DiscountValueType | None = None
    discount_value: MoneyAmount | None = Field(default=None, gt=0)
    starts_at: datetime | None = Field(default=None, description="Без часового пояса используется Europe/Moscow")
    ends_at: datetime | None = Field(default=None, description="Без часового пояса используется Europe/Moscow")
    is_active: bool | None = None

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

    @field_validator("name", mode="before")
    @classmethod
    def normalize_name(cls, value: str | None) -> str | None:
        if isinstance(value, str):
            return " ".join(value.strip().split())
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
    def validate_dates(self) -> "AdminDiscountUpdateRequest":
        if self.ends_at is not None and self.starts_at is not None and self.starts_at >= self.ends_at:
            raise ValueError("Дата начала должна быть строго раньше даты окончания")
        return self

    @model_validator(mode="after")
    def reject_null_required_fields(self) -> "AdminDiscountUpdateRequest":
        for field in ('name', 'discount_type', 'discount_value', 'is_active'):
            if field in self.model_fields_set and getattr(self, field) is None:
                raise ValueError(f"{field} не может быть null")
        return self


class AdminDiscountDetailResponse(BaseModel):
    id: int
    name: str
    type: str
    discount_type: str
    discount_value: Decimal
    is_active: bool
    starts_at: datetime | None = None
    ends_at: datetime | None = None
    updated_at: datetime | None = None
    products: list[AdminDiscountProductResponse] = Field(default_factory=list)
    categories: list[AdminDiscountCategoryResponse] = Field(default_factory=list)
