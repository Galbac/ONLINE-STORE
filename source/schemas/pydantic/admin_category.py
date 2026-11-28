from datetime import datetime
from math import ceil
from typing import Any

from pydantic import BaseModel, Field, model_validator
from source.schemas.pydantic.constraints import DatabaseId, PaginationPage


class MessageResponse(BaseModel):
    message: str


class AdminCategoryListQueryParams(BaseModel):
    page: PaginationPage = Field(default=1, ge=1)
    limit: int = Field(default=50, ge=1, le=100)
    q: str | None = Field(default=None, min_length=1, max_length=100)
    parent_id: DatabaseId | None = Field(default=None, ge=1)
    is_active: bool | None = None
    include_deleted: bool = False

    @model_validator(mode="after")
    def normalize_strings(self) -> "AdminCategoryListQueryParams":
        if self.q is not None:
            self.q = self.q.strip()
            if not self.q:
                self.q = None
        return self

    @property
    def offset(self) -> int:
        return (self.page - 1) * self.limit


class AdminCategoryCreateRequest(BaseModel):
    name: str = Field(min_length=1, max_length=255)
    slug: str | None = Field(default=None, min_length=2, max_length=200)
    description: str | None = None
    parent_id: DatabaseId | None = Field(default=None, ge=1)
    image_id: DatabaseId | None = Field(default=None, ge=1)
    sort_order: int = Field(default=0, ge=0, le=2**31 - 1)
    is_active: bool = True
    meta_title: str | None = Field(default=None, max_length=255)
    meta_description: str | None = Field(default=None, max_length=500)
    seo: dict | None = None

    @model_validator(mode="before")
    @classmethod
    def unpack_seo_payload(cls, data: Any) -> Any:
        if isinstance(data, dict):
            data = dict(data)
            seo = data.get("seo")
            if isinstance(seo, dict):
                if "meta_title" not in data and "meta_title" in seo:
                    data["meta_title"] = seo["meta_title"]
                if "meta_description" not in data and "meta_description" in seo:
                    data["meta_description"] = seo["meta_description"]
        return data

    @model_validator(mode="after")
    def normalize_strings(self) -> "AdminCategoryCreateRequest":
        self.name = self.name.strip()
        if not self.name:
            raise ValueError("Название категории не может быть пустым")
        if self.slug is not None:
            self.slug = self.slug.strip()
            if not self.slug:
                self.slug = None
        if self.description is not None:
            self.description = self.description.strip()
            if not self.description:
                self.description = None
        if self.meta_title is not None:
            self.meta_title = self.meta_title.strip()
            if not self.meta_title:
                self.meta_title = None
        if self.meta_description is not None:
            self.meta_description = self.meta_description.strip()
            if not self.meta_description:
                self.meta_description = None
        return self


class AdminCategoryUpdateRequest(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=255)
    slug: str | None = Field(default=None, min_length=2, max_length=200)
    description: str | None = None
    parent_id: DatabaseId | None = Field(default=None, ge=1)
    image_id: DatabaseId | None = Field(default=None, ge=1)
    sort_order: int | None = Field(default=None, ge=0, le=2**31 - 1)
    is_active: bool | None = None
    meta_title: str | None = Field(default=None, max_length=255)
    meta_description: str | None = Field(default=None, max_length=500)
    seo: dict | None = None

    @model_validator(mode="before")
    @classmethod
    def unpack_seo_payload(cls, data: Any) -> Any:
        if isinstance(data, dict):
            data = dict(data)
            seo = data.get("seo")
            if isinstance(seo, dict):
                if "meta_title" not in data and "meta_title" in seo:
                    data["meta_title"] = seo["meta_title"]
                if "meta_description" not in data and "meta_description" in seo:
                    data["meta_description"] = seo["meta_description"]
        return data

    @model_validator(mode="after")
    def normalize_strings(self) -> "AdminCategoryUpdateRequest":
        for field in ("name", "slug", "sort_order", "is_active"):
            if field in self.model_fields_set and getattr(self, field) is None:
                raise ValueError(f"{field} cannot be null")
        if self.name is not None:
            self.name = self.name.strip()
            if not self.name:
                raise ValueError("Название категории не может быть пустым")
        if self.slug is not None:
            self.slug = self.slug.strip()
            if not self.slug:
                self.slug = None
        if self.description is not None:
            self.description = self.description.strip()
            if not self.description:
                self.description = None
        if self.meta_title is not None:
            self.meta_title = self.meta_title.strip()
            if not self.meta_title:
                self.meta_title = None
        if self.meta_description is not None:
            self.meta_description = self.meta_description.strip()
            if not self.meta_description:
                self.meta_description = None
        return self


class AdminCategorySortItemRequest(BaseModel):
    category_id: DatabaseId = Field(gt=0)
    parent_id: DatabaseId | None = Field(default=None, gt=0)
    sort_order: int = Field(ge=0, le=2**31 - 1)


class AdminCategorySortRequest(BaseModel):
    items: list[AdminCategorySortItemRequest] = Field(min_length=1)


class AdminCategoryListItemResponse(BaseModel):
    id: int
    name: str
    slug: str
    parent_id: int | None = None
    image_url: str | None = None
    sort_order: int
    is_active: bool
    is_deleted: bool
    products_count: int
    created_at: datetime


class AdminCategoryShortResponse(BaseModel):
    id: int
    name: str
    slug: str


class AdminCategoryImageResponse(BaseModel):
    id: int
    url: str


class AdminCategorySeoResponse(BaseModel):
    meta_title: str | None = None
    meta_description: str | None = None


class AdminCategoryDetailResponse(BaseModel):
    id: int
    name: str
    slug: str
    description: str | None = None
    parent_id: int | None = None
    parent: AdminCategoryShortResponse | None = None
    children: list[AdminCategoryShortResponse] | None = None
    image: AdminCategoryImageResponse | None = None
    image_url: str | None = None
    sort_order: int
    is_active: bool
    products_count: int | None = None
    seo: AdminCategorySeoResponse | None = None
    created_at: datetime | None = None
    updated_at: datetime | None = None


class AdminCategoryListResponse(BaseModel):
    items: list[AdminCategoryListItemResponse]
    total: int
    page: int
    limit: int
    pages: int

    @classmethod
    def build(
        cls,
        *,
        items: list[AdminCategoryListItemResponse],
        total: int,
        page: int,
        limit: int,
    ) -> "AdminCategoryListResponse":
        return cls(
            items=items,
            total=total,
            page=page,
            limit=limit,
            pages=ceil(total / limit) if total else 0,
        )
