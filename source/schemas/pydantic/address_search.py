from datetime import date, datetime
from typing import Literal, Self

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

Provider = Literal["photon", "dadata", "yandex"]
Channel = Literal["website", "admin"]
PROVIDERS: tuple[Provider, ...] = ("photon", "dadata", "yandex")


class ProviderRoute(BaseModel):
    primary: Provider = "photon"
    automatic: bool = True
    first: Provider | None = "dadata"
    second: Provider | None = "yandex"

    @model_validator(mode="after")
    def distinct_providers(self) -> Self:
        if self.second and not self.first:
            raise ValueError("Выберите первый резервный сервис")
        providers = [p for p in (self.primary, self.first, self.second) if p]
        if len(set(providers)) != len(providers):
            raise ValueError("Сервисы поиска не должны повторяться")
        return self

    def chain(self) -> list[Provider]:
        return [self.primary] + [p for p in (self.first, self.second) if self.automatic and p]


class SearchPreferences(BaseModel):
    website: ProviderRoute = Field(default_factory=ProviderRoute)
    admin: ProviderRoute = Field(default_factory=ProviderRoute)


class ReversePoint(BaseModel):
    model_config = ConfigDict(extra="forbid")
    latitude: float = Field(ge=-90, le=90, allow_inf_nan=False)
    longitude: float = Field(ge=-180, le=180, allow_inf_nan=False)


class SearchQuery(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")
    query: str = Field(min_length=3, max_length=200)
    city: str = Field(default="", max_length=100)
    local_only: bool = False
    entrance: str = Field(default="", max_length=20)
    kind: Literal["city", "address"] = "address"

    @field_validator("query", "city", mode="before")
    @classmethod
    def clean_input(cls, value: object) -> object:
        if isinstance(value, str):
            return " ".join(value.split()).strip(" ,.;!?")
        return value


class SearchCheck(SearchQuery):
    provider: Provider | None = None

    @field_validator("local_only")
    @classmethod
    def require_provider_access(cls, value: bool) -> bool:
        if value:
            raise ValueError("Для поиска только в локальной базе используйте проверку подсказок")
        return value


class Candidate(BaseModel):
    title: str
    decision: Literal["accepted", "hint", "rejected"]
    reason: str = ""


class Suggestion(BaseModel):
    parent_city: str = ""
    warning: str = ""
    requires_confirmation: bool = False
    map_center: tuple[float, float] | None = None
    source_title: str = Field(default="", exclude=True)
    source_error: str = Field(default="", exclude=True)
    city: str
    street: str = ""
    house: str = ""
    building: str = ""
    latitude: float | None = Field(default=None, ge=-90, le=90)
    longitude: float | None = Field(default=None, ge=-180, le=180)


class SearchResult(BaseModel):
    local: bool = False
    issue: str = ""
    provider: Provider | None = None
    items: list[Suggestion] = Field(default_factory=list)


class CheckResult(SearchResult):
    candidates: list[Candidate] = Field(default_factory=list)
    status: Literal["ok", "empty", "filtered", "hint", "error", "timeout", "unconfigured", "limit"]
    elapsed_ms: int


class ProviderState(BaseModel):
    configured: bool
    status: str | None = None
    checked_at: datetime | None = None
    elapsed_ms: int | None = None
    requests: int = 0
    average_ms: int = 0
    successful: int = 0
    rejected: int = 0
    measured: int = 0


class ChannelUsage(BaseModel):
    searches: int = 0
    hits: list[int]
    attempts: list[int]
    misses: int = 0
    average_ms: int = 0
    reasons: dict[str, int] = Field(default_factory=dict)


class DailyUsage(BaseModel):
    day: date
    requests: dict[Provider, int]
    dadata_used: int | None = None
    dadata_remaining: int | None = None
    synced_at: datetime | None = None


class SearchChange(BaseModel):
    id: int
    created_at: datetime
    login: str
    previous: SearchPreferences | None
    current: SearchPreferences


class SearchOverview(BaseModel):
    preferences: SearchPreferences
    providers: dict[Provider, ProviderState]
    channels: dict[Channel, ChannelUsage]
    daily: list[DailyUsage] = Field(default_factory=list)
    quota_status: Literal["unconfigured", "error", "ok", "pending"] = "pending"


class AddressReview(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: int
    city: str
    street: str
    house: str
    building: str
    entrance: str
    reason: str
    attempts: int
    deliveries: int
    verified: bool
    latitude: float | None
    longitude: float | None
    updated_date: datetime


class ReviewPoint(BaseModel):
    latitude: float = Field(ge=-90, le=90)
    longitude: float = Field(ge=-180, le=180)
    updated_date: datetime

    @model_validator(mode="after")
    def valid_point(self) -> Self:
        if self.latitude == self.longitude == 0:
            raise ValueError("Укажите точку на карте")
        return self
