from decimal import Decimal
from math import ceil
from typing import Any, Literal

from datetime import date, datetime

from pydantic import BaseModel, ConfigDict, Field, model_validator

from source.schemas.pydantic.constraints import DatabaseId, MoneyAmount, PaginationPage, ProductQuantity
from source.schemas.pydantic.product import FoodInfo, ProductType
from source.schemas.pydantic.product_view import ProductViewPeriod


AdminProductSort = Literal["newest", "name_asc", "price_asc", "stock_asc", "views_desc", "views_asc"]
ProductStockOperation = Literal["set", "increase", "decrease"]


class AdminProductStoreUpdateRequest(BaseModel):
    stock_quantity: Decimal | None = Field(default=None, ge=0, max_digits=12, decimal_places=3)
    price: Decimal | None = Field(default=None, ge=0, max_digits=12, decimal_places=2)
    old_price: Decimal | None = Field(default=None, ge=0, max_digits=12, decimal_places=2)

    @model_validator(mode="after")
    def validate_update(self) -> "AdminProductStoreUpdateRequest":
        if not self.model_fields_set:
            raise ValueError("Укажите цену или остаток")
        if "stock_quantity" in self.model_fields_set and self.stock_quantity is None:
            raise ValueError("Остаток не может быть пустым")
        return self


class AdminProductStoreResponse(BaseModel):
    store_id: int
    store_name: str
    address: str
    stock_quantity: Decimal
    reserved_quantity: Decimal
    price: Decimal
    old_price: Decimal | None
    uses_base_price: bool
    customer_price: Decimal


class AdminProductFilters(BaseModel):
    q: str | None = Field(default=None, min_length=1, max_length=100)
    category_id: DatabaseId | None = Field(default=None, ge=1)
    is_active: bool | None = None
    is_available: bool | None = None
    in_stock: bool | None = None
    low_stock: bool | None = None
    product_type: ProductType | None = None
    sync_status: str | None = Field(default=None, min_length=1, max_length=50)
    sort: AdminProductSort = "newest"
    views_from: date | None = None
    views_to: date | None = None
    has_views: bool | None = None
    has_image: bool | None = None

    @model_validator(mode="after")
    def normalize_strings(self) -> "AdminProductFilters":
        if self.q is not None:
            self.q = self.q.strip()
            if not self.q:
                self.q = None
        if self.sync_status is not None:
            self.sync_status = self.sync_status.strip()
            if not self.sync_status:
                self.sync_status = None
        return self

    @property
    def include_views(self) -> bool:
        return (
            self.views_from is not None or self.views_to is not None
            or self.has_views is not None or self.sort in ("views_desc", "views_asc")
        )


class AdminProductExportQueryParams(AdminProductFilters):
    views_period: ProductViewPeriod | None = None
    sort: AdminProductSort = "name_asc"


class AdminProductListQueryParams(AdminProductFilters):
    page: PaginationPage = Field(default=1, ge=1)
    limit: int = Field(default=50, ge=1, le=100)

    @property
    def offset(self) -> int:
        return (self.page - 1) * self.limit


PORK_FORBIDDEN_KEYWORDS = (
    "свинин",
    "бекон",
    "сало",
    "шпик",
    "хрящ свиной",
    "pork",
    "bacon",
    "lard",
)


class AdminProductCreateRequest(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)

    name: str = Field(min_length=2, max_length=255)
    slug: str = Field(min_length=2, max_length=255)
    description: str | None = None
    food_info: FoodInfo | None = None
    category_id: DatabaseId = Field(ge=1)
    price: MoneyAmount = Field(gt=0)
    old_price: MoneyAmount | None = Field(default=None, gt=0)
    unit: str = Field(min_length=1, max_length=20)
    product_type: ProductType
    quantity_step: ProductQuantity = Field(gt=0)
    min_quantity: ProductQuantity = Field(gt=0)
    stock_quantity: ProductQuantity = Field(default=Decimal("0"), ge=0)
    low_stock_threshold: ProductQuantity = Field(ge=0)
    is_halal: bool = False
    is_active: bool = True
    is_available: bool = True
    sku: str | None = Field(default=None, min_length=1, max_length=100)
    barcode: str | None = Field(default=None, min_length=1, max_length=100)
    meta_title: str | None = Field(default=None, max_length=255)
    meta_description: str | None = Field(default=None, max_length=500)
    seo: dict | None = None

    @model_validator(mode="before")
    @classmethod
    def unpack_seo_payload(cls, data: Any) -> Any:
        if isinstance(data, dict):
            seo = data.get("seo")
            if isinstance(seo, dict):
                if not data.get("meta_title") and seo.get("meta_title"):
                    data["meta_title"] = seo["meta_title"]
                if not data.get("meta_description") and seo.get("meta_description"):
                    data["meta_description"] = seo["meta_description"]
        return data

    @model_validator(mode="after")
    def validate_product_quantities(self) -> "AdminProductCreateRequest":
        self.name = self.name.strip()
        self.slug = self.slug.strip()
        self.unit = self.unit.strip()
        self.sku = self.sku.strip() if self.sku is not None else None
        self.barcode = self.barcode.strip() if self.barcode is not None else None
        if self.is_halal:
            text_to_check = f"{self.name} {self.description or ''}".lower()
            if any(kw in text_to_check for kw in PORK_FORBIDDEN_KEYWORDS):
                raise ValueError("Свинина и продукция свиного происхождения категорически не могут быть маркированы Халяль!")
        if self.product_type == "piece":
            if self.min_quantity < 1:
                raise ValueError("Минимальное количество для штучных товаров должно быть больше или равно 1")
            if self.quantity_step != Decimal("1"):
                raise ValueError("Шаг количества для штучных товаров должен быть равен 1")
        if self.product_type == "weight" and self.quantity_step not in {
            Decimal("0.1"),
            Decimal("0.5"),
            Decimal("1"),
        }:
            raise ValueError("Шаг количества для весовых товаров должен быть 0.1, 0.5 или 1")
        return self


class AdminProductUpdateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    name: str | None = Field(default=None, min_length=2, max_length=255)
    slug: str | None = Field(default=None, min_length=2, max_length=255)
    description: str | None = None
    food_info: FoodInfo | None = None
    category_id: DatabaseId | None = Field(default=None, ge=1)
    price: MoneyAmount | None = Field(default=None, gt=0)
    old_price: MoneyAmount | None = Field(default=None, gt=0)
    unit: str | None = Field(default=None, min_length=1, max_length=20)
    product_type: ProductType | None = None
    quantity_step: ProductQuantity | None = Field(default=None, gt=0)
    min_quantity: ProductQuantity | None = Field(default=None, gt=0)
    low_stock_threshold: ProductQuantity | None = Field(default=None, ge=0)
    is_halal: bool | None = None
    is_active: bool | None = None
    is_available: bool | None = None
    sku: str | None = Field(default=None, min_length=1, max_length=100)
    barcode: str | None = Field(default=None, min_length=1, max_length=100)
    stock_quantity: ProductQuantity | None = Field(default=None, ge=0)
    meta_title: str | None = Field(default=None, max_length=255)
    meta_description: str | None = Field(default=None, max_length=500)
    seo: dict | None = None

    @model_validator(mode="before")
    @classmethod
    def unpack_seo_payload(cls, data: Any) -> Any:
        if isinstance(data, dict):
            seo = data.get("seo")
            if isinstance(seo, dict):
                if not data.get("meta_title") and seo.get("meta_title"):
                    data["meta_title"] = seo["meta_title"]
                if not data.get("meta_description") and seo.get("meta_description"):
                    data["meta_description"] = seo["meta_description"]
        return data

    @model_validator(mode="after")
    def normalize_strings(self) -> "AdminProductUpdateRequest":
        if self.name is not None:
            self.name = self.name.strip()
        if self.slug is not None:
            self.slug = self.slug.strip()
        if self.unit is not None:
            self.unit = self.unit.strip()
        if self.sku is not None:
            self.sku = self.sku.strip()
        if self.barcode is not None:
            self.barcode = self.barcode.strip()
        if self.is_halal is True:
            text_to_check = f"{self.name or ''} {self.description or ''}".lower()
            if any(kw in text_to_check for kw in PORK_FORBIDDEN_KEYWORDS):
                raise ValueError("Свинина и продукция свиного происхождения категорически не могут быть маркированы Халяль!")
        return self

    @model_validator(mode="after")
    def reject_null_required_fields(self) -> "AdminProductUpdateRequest":
        for field in ('name', 'slug', 'price', 'unit', 'product_type', 'quantity_step', 'min_quantity', 'low_stock_threshold', 'is_halal', 'is_active', 'is_available', 'stock_quantity'):
            if field in self.model_fields_set and getattr(self, field) is None:
                raise ValueError(f"{field} не может быть null")
        return self


class ProductAvailabilityUpdateRequest(BaseModel):
    is_available: bool
    reason: str | None = Field(default=None, max_length=500)

    @model_validator(mode="after")
    def normalize_reason(self) -> "ProductAvailabilityUpdateRequest":
        if self.reason is not None:
            self.reason = self.reason.strip()
            if not self.reason:
                self.reason = None
        return self


class ProductStockUpdateRequest(BaseModel):
    stock_quantity: ProductQuantity = Field(ge=0)
    low_stock_threshold: ProductQuantity | None = Field(default=None, ge=0)
    operation: ProductStockOperation = "set"
    reason: str | None = Field(default=None, max_length=500)

    @model_validator(mode="after")
    def normalize_reason(self) -> "ProductStockUpdateRequest":
        if self.reason is not None:
            self.reason = self.reason.strip()
            if not self.reason:
                self.reason = None
        return self


class AdminProductCategoryResponse(BaseModel):
    id: int
    name: str


class AdminProductImageResponse(BaseModel):
    id: int
    product_id: int | None = None
    file_id: int | None = None
    url: str
    sort_order: int
    is_main: bool | None = None
    created_at: datetime | None = None


class ProductImageSortItemRequest(BaseModel):
    image_id: DatabaseId = Field(gt=0)
    sort_order: int = Field(gt=0, le=2**31 - 1)
    is_main: bool = False


class ProductImagesSortRequest(BaseModel):
    images: list[ProductImageSortItemRequest] = Field(min_length=1)

    @model_validator(mode="after")
    def validate_single_main(self) -> "ProductImagesSortRequest":
        if sum(1 for image in self.images if image.is_main) > 1:
            raise ValueError("Только одно изображение может быть основным")
        return self


class AdminProductImagesSortResponse(BaseModel):
    items: list[AdminProductImageResponse]


class AdminProductSeoResponse(BaseModel):
    meta_title: str | None = None
    meta_description: str | None = None


class AdminProductListItemResponse(BaseModel):
    id: int
    preview_image_url: str | None = None
    total_views: int | None = None
    name: str
    slug: str
    sku: str | None = None
    barcode: str | None = None
    category: AdminProductCategoryResponse | None = None
    price: Decimal
    unit: str
    product_type: str
    stock_quantity: Decimal
    low_stock_threshold: Decimal
    is_halal: bool = False
    is_active: bool
    is_available: bool
    sync_status: str | None = None
    external_1c_id: str | None = None


class AdminProductDetailResponse(BaseModel):
    id: int
    name: str
    slug: str
    description: str | None = None
    food_info: FoodInfo | None = None
    category_id: int | None = None
    price: Decimal
    old_price: Decimal | None = None
    unit: str
    product_type: str
    quantity_step: Decimal
    min_quantity: Decimal
    has_store_stock: bool | None = None
    stock_quantity: Decimal
    low_stock_threshold: Decimal
    is_halal: bool = False
    is_active: bool
    is_available: bool
    sku: str | None = None
    barcode: str | None = None
    external_1c_id: str | None = None
    sync_status: str | None = None
    images: list[AdminProductImageResponse] = Field(default_factory=list)
    seo: AdminProductSeoResponse | None = None


class AdminProductUpdateResponse(BaseModel):
    id: int
    name: str
    slug: str
    price: Decimal
    is_active: bool
    is_available: bool
    updated_at: datetime


class ProductAvailabilityResponse(BaseModel):
    id: int
    is_available: bool
    reason: str | None = None
    updated_at: datetime


class ProductStockResponse(BaseModel):
    id: int
    stock_quantity: Decimal
    low_stock_threshold: Decimal
    is_available: bool
    stock_display: str
    updated_at: datetime


class MessageResponse(BaseModel):
    message: str


class AdminProductListResponse(BaseModel):
    items: list[AdminProductListItemResponse]
    total: int
    page: int
    limit: int
    pages: int

    @classmethod
    def build(
        cls,
        *,
        items: list[AdminProductListItemResponse],
        total: int,
        page: int,
        limit: int,
    ) -> "AdminProductListResponse":
        return cls(
            items=items,
            total=total,
            page=page,
            limit=limit,
            pages=ceil(total / limit) if total else 0,
        )
