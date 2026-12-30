from datetime import datetime
from uuid import UUID
from typing import Annotated, Literal
from urllib.parse import unquote, urlsplit

from pydantic import AfterValidator, AwareDatetime, BaseModel, ConfigDict, Field, field_validator, model_validator

from source.schemas.pydantic.constraints import DatabaseId
from source.utils.public_link import validate_public_link


BannerChannel = Literal["web", "app"]


def validate_story_video(value: str | None) -> str | None:
    url = validate_public_link(value)
    if not url:
        return None
    parts = urlsplit(url)
    path = unquote(parts.path)
    if (
        not (parts.scheme == "https" or url.startswith("/media/"))
        or "@" in parts.netloc or ".." in path.split("/") or "\\" in path
        or not path.lower().endswith(".mp4")
        or any(c.isspace() for c in url)
    ):
        raise ValueError("Для истории укажите HTTPS-ссылку на MP4 или файл из медиатеки")
    return url


StoryVideo = Annotated[str | None, Field(max_length=500), AfterValidator(validate_story_video)]


class StoryFrame(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")
    validate_urls = field_validator("link", "image_url")(validate_public_link)

    image_url: str | None = Field(default=None, max_length=500)
    video_url: StoryVideo = None
    title: str | None = Field(default=None, max_length=255)
    subtitle: str | None = Field(default=None, max_length=500)
    button_text: str | None = Field(default=None, min_length=1, max_length=32)
    link: str | None = Field(default=None, max_length=500)
    duration_seconds: int | None = Field(default=None, ge=1, le=120, strict=True)

    @model_validator(mode="after")
    def require_media(self) -> "StoryFrame":
        if not self.image_url and not self.video_url:
            raise ValueError("Для кадра нужна фотография или видео")
        return self


class BannerStory(BaseModel):
    story_frames: list[StoryFrame] = Field(default_factory=list, max_length=20)
    advertiser: str | None = Field(default=None, min_length=1, max_length=255)
    erid: str | None = Field(default=None, min_length=1, max_length=100, pattern=r"^\S+$")


class BannerPublication(BaseModel):
    web_enabled: bool = True
    hero_enabled: bool = True
    stories_enabled: bool = True
    feed_enabled: bool = False
    starts_at: AwareDatetime | None = None
    ends_at: AwareDatetime | None = None

    @model_validator(mode="after")
    def validate_publication(self) -> "BannerPublication":
        if not (self.web_enabled or self.hero_enabled or self.stories_enabled or self.feed_enabled):
            raise ValueError("Выберите хотя бы одно место показа баннера")
        if self.starts_at and self.ends_at and self.starts_at >= self.ends_at:
            raise ValueError("Завершение показа должно быть позже начала")
        return self


class BannerClickRequest(BaseModel):
    visitor_id: UUID
    placement: Literal["web", "hero", "story", "feed", "push"]


class BannerResponse(BannerPublication, BannerStory):
    clicks: dict[str, int] | None = None
    id: int
    title: str
    subtitle: str | None = None
    badge: str | None = None
    image_url: str | None = None
    mobile_image_url: str | None = None
    story_video_url: StoryVideo = None
    button_text: str | None = None
    link: str | None = None
    bg_color: str = "#059669"
    sort_order: int = 0
    is_active: bool = True
    created_date: datetime

    model_config = ConfigDict(from_attributes=True)


class BannerPush(BaseModel):
    push_title: str | None = Field(default=None, min_length=1, max_length=65)
    push_body: str | None = Field(default=None, min_length=1, max_length=180)

    @model_validator(mode="after")
    def validate_push(self) -> "BannerPush":
        if ("push_title" in self.model_fields_set) != ("push_body" in self.model_fields_set) or bool(self.push_title) != bool(self.push_body):
            raise ValueError("Укажите заголовок и текст уведомления вместе")
        return self


class AdminBannerResponse(BannerResponse):
    updated_date: datetime | None = None
    store_title: str | None = None
    store_id: DatabaseId | None = None
    push_title: str | None = None
    push_body: str | None = None
    push_sent: bool = False


class BannerCreateRequest(BannerPublication, BannerStory, BannerPush):
    store_id: DatabaseId | None = None
    model_config = ConfigDict(str_strip_whitespace=True)
    validate_urls = field_validator("link", "image_url", "mobile_image_url")(validate_public_link)

    title: str = Field(min_length=1, max_length=255)
    subtitle: str | None = Field(default=None, max_length=255)
    badge: str | None = Field(default=None, max_length=100)
    image_url: str | None = Field(default=None, max_length=500)
    mobile_image_url: str | None = Field(default=None, max_length=500)
    story_video_url: StoryVideo = None
    button_text: str | None = Field(default=None, min_length=1, max_length=32)
    link: str | None = Field(default=None, max_length=500)
    bg_color: str = Field(default="#059669", max_length=50)
    sort_order: int = Field(default=0, ge=0, le=2**31 - 1)
    is_active: bool = True


class BannerUpdateRequest(BannerStory, BannerPush):
    expected_updated_date: AwareDatetime | None = None
    store_id: DatabaseId | None = None
    model_config = ConfigDict(str_strip_whitespace=True)
    validate_urls = field_validator("link", "image_url", "mobile_image_url")(validate_public_link)

    title: str | None = Field(default=None, min_length=1, max_length=255)
    subtitle: str | None = Field(default=None, max_length=255)
    badge: str | None = Field(default=None, max_length=100)
    image_url: str | None = Field(default=None, max_length=500)
    mobile_image_url: str | None = Field(default=None, max_length=500)
    story_video_url: StoryVideo = None
    button_text: str | None = Field(default=None, min_length=1, max_length=32)
    link: str | None = Field(default=None, max_length=500)
    bg_color: str | None = Field(default=None, max_length=50)
    sort_order: int | None = Field(default=None, ge=0, le=2**31 - 1)
    is_active: bool | None = None
    web_enabled: bool | None = None
    hero_enabled: bool | None = None
    stories_enabled: bool | None = None
    feed_enabled: bool | None = None
    starts_at: AwareDatetime | None = None
    ends_at: AwareDatetime | None = None

    @model_validator(mode="after")
    def reject_null_required_fields(self) -> "BannerUpdateRequest":
        for field in ('title', 'bg_color', 'sort_order', 'is_active', 'web_enabled', 'hero_enabled', 'stories_enabled', 'feed_enabled'):
            if field in self.model_fields_set and getattr(self, field) is None:
                raise ValueError(f"{field} не может быть null")
        # The service validates omitted placements against the locked row.
        fields = self.model_dump(exclude_unset=True)
        if not {"web_enabled", "hero_enabled", "stories_enabled", "feed_enabled"} <= fields.keys():
            fields = {key: fields[key] for key in ("starts_at", "ends_at") if key in fields}
        BannerPublication.model_validate(fields)
        return self


class BannerListResponse(BaseModel):
    items: list[BannerResponse]
    total: int
    page: int = 1
    limit: int = 20
    pages: int = 0


class AdminBannerListResponse(BannerListResponse):
    items: list[AdminBannerResponse]
