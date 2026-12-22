from pydantic import model_validator, field_validator
from datetime import datetime
from pydantic import BaseModel, ConfigDict, Field


from source.utils.public_link import validate_public_link


class BannerResponse(BaseModel):
    id: int
    title: str
    subtitle: str | None = None
    badge: str | None = None
    image_url: str | None = None
    mobile_image_url: str | None = None
    button_text: str | None = None
    link: str | None = None
    bg_color: str = "#059669"
    sort_order: int = 0
    is_active: bool = True
    created_date: datetime

    model_config = ConfigDict(from_attributes=True)


class BannerCreateRequest(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)
    validate_urls = field_validator("link", "image_url", "mobile_image_url")(validate_public_link)

    title: str = Field(min_length=1, max_length=255)
    subtitle: str | None = Field(default=None, max_length=255)
    badge: str | None = Field(default=None, max_length=100)
    image_url: str | None = Field(default=None, max_length=500)
    mobile_image_url: str | None = Field(default=None, max_length=500)
    button_text: str | None = Field(default=None, min_length=1, max_length=32)
    link: str | None = Field(default=None, max_length=500)
    bg_color: str = Field(default="#059669", max_length=50)
    sort_order: int = Field(default=0, ge=0, le=2**31 - 1)
    is_active: bool = True


class BannerUpdateRequest(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)
    validate_urls = field_validator("link", "image_url", "mobile_image_url")(validate_public_link)

    title: str | None = Field(default=None, min_length=1, max_length=255)
    subtitle: str | None = Field(default=None, max_length=255)
    badge: str | None = Field(default=None, max_length=100)
    image_url: str | None = Field(default=None, max_length=500)
    mobile_image_url: str | None = Field(default=None, max_length=500)
    button_text: str | None = Field(default=None, min_length=1, max_length=32)
    link: str | None = Field(default=None, max_length=500)
    bg_color: str | None = Field(default=None, max_length=50)
    sort_order: int | None = Field(default=None, ge=0, le=2**31 - 1)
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
    page: int = 1
    limit: int = 20
    pages: int = 0
