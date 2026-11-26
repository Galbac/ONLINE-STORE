from pydantic import model_validator
from datetime import datetime
from pydantic import BaseModel, ConfigDict, Field


class BannerResponse(BaseModel):
    id: int
    title: str
    subtitle: str | None = None
    badge: str | None = None
    image_url: str | None = None
    link: str | None = None
    bg_color: str = "#059669"
    sort_order: int = 0
    is_active: bool = True
    created_date: datetime

    model_config = ConfigDict(from_attributes=True)


class BannerCreateRequest(BaseModel):
    title: str = Field(min_length=1, max_length=255)
    subtitle: str | None = Field(default=None, max_length=255)
    badge: str | None = Field(default=None, max_length=100)
    image_url: str | None = Field(default=None, max_length=500)
    link: str | None = Field(default=None, max_length=500)
    bg_color: str = Field(default="#059669", max_length=50)
    sort_order: int = Field(default=0, ge=0)
    is_active: bool = True


class BannerUpdateRequest(BaseModel):
    title: str | None = Field(default=None, min_length=1, max_length=255)
    subtitle: str | None = Field(default=None, max_length=255)
    badge: str | None = Field(default=None, max_length=100)
    image_url: str | None = Field(default=None, max_length=500)
    link: str | None = Field(default=None, max_length=500)
    bg_color: str | None = Field(default=None, max_length=50)
    sort_order: int | None = Field(default=None, ge=0)
    is_active: bool | None = None

    @model_validator(mode="after")
    def reject_null_required_fields(self) -> "BannerUpdateRequest":
        for field in ('title', 'bg_color', 'sort_order', 'is_active'):
            if field in self.model_fields_set and getattr(self, field) is None:
                raise ValueError(f"{field} не может быть null")
        return self


class BannerListResponse(BaseModel):
    items: list[BannerResponse]
    total: int
