from datetime import datetime
from typing import Annotated, Literal
from uuid import UUID

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator

Store = Literal["app_store", "google_play", "rustore"]
Build = Annotated[int, Field(strict=True, ge=1, le=2_100_000_000)]
Version = Annotated[str, Field(max_length=32, pattern=r"^[0-9]+\.[0-9]+\.[0-9]+$")]
Decision = Literal["disabled", "current", "optional", "required"]


class Policy(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    enabled: bool = False
    version: Version | None = None
    build: Build | None = None
    minimum: Build | None = None
    mandatory: bool = False
    mandatory_from: AwareDatetime | None = None
    url: str = Field(default="", max_length=512)
    title: str = Field(default="Обновите приложение", min_length=1, max_length=90)
    description: str = Field(default="Доступна новая версия приложения «Победа».", min_length=1, max_length=600)
    changes: str = Field(default="", max_length=2000)
    support_phone: str = Field(default="", pattern=r"^(\+[1-9][0-9]{6,14})?$")

    @model_validator(mode="after")
    def validate_release(self):
        if self.minimum and self.build and self.minimum > self.build:
            raise ValueError("Минимальная сборка выше актуальной")
        if self.enabled and not (self.version and self.build and self.url):
            raise ValueError("Укажите версию, сборку и ссылку на приложение")
        if self.enabled and self.mandatory and not (self.minimum and self.support_phone):
            raise ValueError("Укажите минимальную сборку и телефон поддержки")
        return self

    def decision(self, build: int, now: datetime) -> Decision:
        if not self.enabled or not self.build:
            return "disabled"
        if build >= self.build:
            return "current"
        if self.mandatory and self.minimum and build < self.minimum:
            if self.mandatory_from is None or now >= self.mandatory_from:
                return "required"
        return "optional"


class UpdateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    revision: int = Field(ge=0)
    policy: Policy
    confirmed_build: Build | None = None


class AppCheck(BaseModel):
    store: Store
    decision: Decision
    policy: Policy | None


class Report(BaseModel):
    model_config = ConfigDict(extra="forbid")
    installation: UUID
    version: Version
    build: Build
    click: bool = False


class VersionCount(BaseModel):
    version: str
    build: int
    installations: int
    users: int
    upgraded: int
    clicks: int


class ReleaseView(BaseModel):
    store: Store
    revision: int
    policy: Policy
    stats: list[VersionCount]


class Releases(BaseModel):
    items: list[ReleaseView]
