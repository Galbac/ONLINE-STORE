from math import ceil

from pydantic import BaseModel, Field, model_validator

from source.schemas.pydantic.constraints import DatabaseId, PaginationPage
from source.schemas.pydantic.product import ProductShortResponse


class FavoritesQueryParams(BaseModel):
    page: PaginationPage = Field(default=1, ge=1)
    limit: int = Field(default=24, ge=1, le=100)

    include_index: bool = False
    product_ids: list[DatabaseId] | None = Field(default=None, min_length=1, max_length=100)

    @model_validator(mode="after")
    def check_batch(self) -> "FavoritesQueryParams":
        if self.product_ids and (self.page != 1 or self.include_index or len(self.product_ids) > self.limit):
            raise ValueError("Неверный размер или параметры выборки избранного")
        return self

    @property
    def offset(self) -> int:
        return (self.page - 1) * self.limit


class FavoriteProductResponse(ProductShortResponse):
    pass


class FavoriteActionResponse(BaseModel):
    message: str
    product_id: int


class FavoriteIndexItem(BaseModel):
    id: int
    name: str


class FavoritesResponse(BaseModel):
    index: list[FavoriteIndexItem] | None = None
    items: list[FavoriteProductResponse]
    total: int
    page: int
    limit: int
    pages: int

    @classmethod
    def build(
        cls,
        *,
        items: list[FavoriteProductResponse],
        total: int,
        page: int,
        limit: int,
    ) -> "FavoritesResponse":
        return cls(
            items=items,
            total=total,
            page=page,
            limit=limit,
            pages=ceil(total / limit) if total else 0,
        )
