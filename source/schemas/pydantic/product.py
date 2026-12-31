from decimal import Decimal
from math import ceil
from typing import Literal
from datetime import datetime

from pydantic import BaseModel, ConfigDict, Field, model_validator
from source.schemas.pydantic.constraints import DatabaseId, LookbackDays, PaginationPage, PriceFilter


ProductSort = Literal["price_asc", "price_desc", "newest", "popular", "name_asc", "name_desc"]
ProductSearchSort = Literal["relevance", ProductSort]
ProductDiscountedSort = Literal["discount_desc", "price_asc", "price_desc", "newest"]
ProductType = Literal["piece", "weight"]


class ProductListQueryParams(BaseModel):
    page: PaginationPage = Field(default=1, ge=1)
    limit: int = Field(default=24, ge=1, le=100)
    category_id: DatabaseId | None = Field(default=None, ge=1)
    barcode: str | None = Field(default=None, pattern=r"^[0-9]{6,32}$")
    category_slug: str | None = Field(default=None, min_length=2, max_length=200)
    brand: str | None = Field(default=None, min_length=1, max_length=150)
    gluten_free: bool | None = None
    in_stock: bool | None = None
    min_price: PriceFilter | None = Field(default=None, ge=0)
    max_price: PriceFilter | None = Field(default=None, ge=0)
    has_discount: bool | None = None
    new_only: bool = False
    product_type: ProductType | None = None
    tag: str | None = None
    article: str | None = Field(default=None, max_length=100)
    store_id: DatabaseId | None = Field(default=None, ge=1)
    sort: ProductSort | None = None

    @model_validator(mode="after")
    def validate_prices(self) -> "ProductListQueryParams":
        if self.min_price is not None and self.max_price is not None and self.min_price > self.max_price:
            raise ValueError("Минимальная цена (min_price) должна быть меньше или равна максимальной цене (max_price)")
        return self

    @property
    def offset(self) -> int:
        return (self.page - 1) * self.limit


class ProductDetailQueryParams(BaseModel):
    store_id: DatabaseId | None = Field(default=None, ge=1)
    with_similar: bool = False
    with_breadcrumbs: bool = True


class ProductSearchQueryParams(BaseModel):
    q: str = Field(min_length=2, max_length=100)
    page: PaginationPage = Field(default=1, ge=1)
    limit: int = Field(default=24, ge=1, le=100)
    category_id: DatabaseId | None = Field(default=None, ge=1)
    brand: str | None = Field(default=None, min_length=1, max_length=150)
    gluten_free: bool | None = None
    in_stock: bool | None = None
    min_price: PriceFilter | None = Field(default=None, ge=0)
    max_price: PriceFilter | None = Field(default=None, ge=0)
    has_discount: bool | None = None
    new_only: bool = False
    product_type: ProductType | None = None
    tag: str | None = None
    article: str | None = Field(default=None, max_length=100)
    store_id: DatabaseId | None = Field(default=None, ge=1)
    sort: ProductSearchSort = "relevance"

    @model_validator(mode="after")
    def normalize_query(self) -> "ProductSearchQueryParams":
        self.q = self.q.strip()
        if len(self.q) < 2:
            raise ValueError("Поисковый запрос (q) должен содержать не менее 2 символов")
        if self.min_price is not None and self.max_price is not None and self.min_price > self.max_price:
            raise ValueError("Минимальная цена (min_price) должна быть меньше или равна максимальной цене (max_price)")
        return self

    @property
    def offset(self) -> int:
        return (self.page - 1) * self.limit


class ProductPopularQueryParams(BaseModel):
    limit: int = Field(default=12, ge=1, le=100)
    category_id: DatabaseId | None = Field(default=None, ge=1)
    period_days: LookbackDays = Field(default=30, ge=1)
    in_stock: bool = True
    store_id: DatabaseId | None = Field(default=None, ge=1)


class ProductDiscountedQueryParams(BaseModel):
    store_id: DatabaseId | None = Field(default=None, ge=1)
    page: PaginationPage = Field(default=1, ge=1)
    limit: int = Field(default=24, ge=1, le=100)
    category_id: DatabaseId | None = Field(default=None, ge=1)
    in_stock: bool = True
    sort: ProductDiscountedSort = "discount_desc"

    @property
    def offset(self) -> int:
        return (self.page - 1) * self.limit


class ProductNewQueryParams(BaseModel):
    limit: int = Field(default=12, ge=1, le=100)
    category_id: DatabaseId | None = Field(default=None, ge=1)
    in_stock: bool = True
    days: LookbackDays = Field(default=30, ge=1)
    store_id: DatabaseId | None = Field(default=None, ge=1)


class ProductSimilarQueryParams(BaseModel):
    store_id: DatabaseId | None = Field(default=None, ge=1)
    limit: int = Field(default=8, ge=1, le=50)
    in_stock: bool = True


class ProductCategoryShortResponse(BaseModel):
    id: int
    name: str
    slug: str


class ProductShortResponse(BaseModel):
    gallery_urls: list[str] = Field(default_factory=list)
    id: int
    name: str
    slug: str
    article: str | None = None
    preview_image_url: str | None = None
    price: Decimal
    old_price: Decimal | None = None
    discount_percent: int | None = None
    unit: str
    product_type: str
    min_quantity: Decimal = Decimal("1")
    quantity_step: Decimal = Decimal("1")
    is_halal: bool = False
    is_available: bool
    stock_display: str
    category: ProductCategoryShortResponse | None = None
    created_at: datetime | None = None
    store_stock_quantity: Decimal | None = None
    store_is_available: bool | None = None


class ProductImageResponse(BaseModel):
    id: int
    url: str
    sort_order: int


class ProductBreadcrumbResponse(BaseModel):
    id: int
    name: str
    slug: str


class ProductSeoResponse(BaseModel):
    meta_title: str | None = None
    meta_description: str | None = None


class StoreStockResponse(BaseModel):
    price: Decimal | None = None
    old_price: Decimal | None = None
    store_id: int
    store_name: str
    address: str
    stock_quantity: Decimal
    is_available: bool


class FoodInfo(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    brand: str | None = Field(default=None, min_length=1, max_length=150)
    gluten_free: bool | None = Field(default=None, strict=True)
    ingredients: str | None = Field(default=None, min_length=1, max_length=4000)
    allergens: str | None = Field(default=None, min_length=1, max_length=1000)
    storage: str | None = Field(default=None, min_length=1, max_length=1000)
    basis: Literal["100 г", "100 мл"] = "100 г"
    kcal: Decimal | None = Field(default=None, ge=0, le=1200, decimal_places=2)
    protein: Decimal | None = Field(default=None, ge=0, le=100, decimal_places=2)
    fat: Decimal | None = Field(default=None, ge=0, le=100, decimal_places=2)
    carbs: Decimal | None = Field(default=None, ge=0, le=100, decimal_places=2)

    @model_validator(mode="after")
    def check_label(self) -> "FoodInfo":
        if not any(getattr(self, key) is not None for key in type(self).model_fields if key != "basis"):
            raise ValueError("Укажите хотя бы одну характеристику товара")
        return self


class ProductDetailResponse(BaseModel):
    id: int
    name: str
    slug: str
    article: str | None = None
    description: str | None = None
    food_info: FoodInfo | None = None
    category: ProductCategoryShortResponse | None = None
    price: Decimal
    old_price: Decimal | None = None
    discount_percent: int | None = None
    unit: str
    product_type: str
    quantity_step: Decimal
    min_quantity: Decimal
    is_halal: bool = False
    is_available: bool
    stock_quantity: Decimal
    stock_display: str
    images: list[ProductImageResponse]
    breadcrumbs: list[ProductBreadcrumbResponse] | None = None
    similar: list[ProductShortResponse] | None = None
    seo: ProductSeoResponse | None = None
    stores_stock: list[StoreStockResponse] = Field(default_factory=list)


class ProductFacetsResponse(BaseModel):
    brands: list[str] = Field(default_factory=list)
    has_gluten_free: bool = False
    has_discounts: bool
    discount_count: int
    has_halal: bool
    halal_count: int
    min_price: Decimal
    max_price: Decimal
    total_count: int


class ProductListResponse(BaseModel):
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
    ) -> "ProductListResponse":
        return cls(
            items=items,
            total=total,
            page=page,
            limit=limit,
            pages=ceil(total / limit) if total else 0,
        )


class ProductSearchResponse(BaseModel):
    query: str
    items: list[ProductShortResponse]
    total: int
    page: int
    limit: int
    pages: int
    category_counts: dict[int, int] = Field(default_factory=dict)
    price_upper_bound: Decimal | None = None

    @classmethod
    def build(
        cls,
        *,
        query: str,
        items: list[ProductShortResponse],
        total: int,
        page: int,
        limit: int,
        category_counts: dict[int, int] | None = None,
        price_upper_bound: Decimal | None = None,
    ) -> "ProductSearchResponse":
        return cls(
            query=query,
            category_counts=category_counts or {},
            price_upper_bound=price_upper_bound,
            items=items,
            total=total,
            page=page,
            limit=limit,
            pages=ceil(total / limit) if total else 0,
        )


class ProductPopularResponse(BaseModel):
    items: list[ProductShortResponse]
    total: int


class ProductDiscountedResponse(BaseModel):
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
    ) -> "ProductDiscountedResponse":
        return cls(
            items=items,
            total=total,
            page=page,
            limit=limit,
            pages=ceil(total / limit) if total else 0,
        )


class ProductNewResponse(BaseModel):
    items: list[ProductShortResponse]
    total: int


class ProductSimilarResponse(BaseModel):
    items: list[ProductShortResponse]
    total: int
