from typing import Literal
from datetime import date, datetime
from decimal import Decimal
from math import ceil

from pydantic import AliasChoices, BaseModel, ConfigDict, Field, field_validator, model_validator

from source.schemas.pydantic.constraints import DatabaseId, MoneyAmount, PaginationOffset, PaginationPage
from source.schemas.pydantic.settings import DayScheduleItem, DayScheduleUpdateItem
from source.utils.delivery import normalize_address_part
from source.utils.schedule import format_schedule_summary, normalize_schedule


class StoreRouteRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    latitude: float = Field(ge=-90, le=90, allow_inf_nan=False)
    longitude: float = Field(ge=-180, le=180, allow_inf_nan=False)
    mode: Literal["car", "walk"] = "walk"


class StoreRouteFrame(StoreRouteRequest):
    request_id: DatabaseId


class StoreRouteResponse(BaseModel):
    distance_m: int = Field(ge=0)
    duration_s: int = Field(ge=0)
    geometry: list[tuple[float, float]] = Field(min_length=2, max_length=2000)


class MessageResponse(BaseModel):
    message: str


class DeliveryOptionItemResponse(BaseModel):
    enabled: bool
    title: str
    description: str | None = None
    min_order_amount: Decimal | None = None
    base_price: Decimal | None = None
    free_from_amount: Decimal | None = None
    has_time_slots: bool | None = None
    price: Decimal | None = None
    has_pickup_points: bool | None = None


class DeliveryOptionsResponse(BaseModel):
    delivery: DeliveryOptionItemResponse
    pickup: DeliveryOptionItemResponse


class AdminDeliverySettingsResponse(BaseModel):
    delivery_title: str = "Доставка"
    pickup_title: str = "Самовывоз"
    delivery_enabled: bool
    pickup_enabled: bool
    min_order_amount: Decimal
    base_delivery_price: Decimal
    free_delivery_from: Decimal | None = None
    time_slots_enabled: bool
    slot_lead_minutes: int = 45
    delivery_comment: str | None = None
    pickup_comment: str | None = None
    default_city: str | None = None
    currency: str
    updated_at: datetime | None = None


class AdminDeliverySettingsUpdateRequest(BaseModel):
    delivery_title: str | None = Field(default=None, min_length=1, max_length=255)
    pickup_title: str | None = Field(default=None, min_length=1, max_length=255)
    delivery_enabled: bool | None = None
    pickup_enabled: bool | None = None
    min_order_amount: MoneyAmount | None = None
    base_delivery_price: MoneyAmount | None = None
    free_delivery_from: MoneyAmount | None = None
    time_slots_enabled: bool | None = None
    slot_lead_minutes: int | None = Field(default=None, ge=0, le=1440, strict=True)
    delivery_comment: str | None = Field(default=None, max_length=1000)
    pickup_comment: str | None = Field(default=None, max_length=1000)
    default_city: str | None = Field(default=None, max_length=100)
    currency: str | None = Field(default=None, min_length=3, max_length=3)

    @field_validator("delivery_title", "pickup_title", mode="before")
    @classmethod
    def normalize_title(cls, value: str) -> str:
        if not isinstance(value, str) or not value.strip():
            raise ValueError("Укажите название способа получения")
        return " ".join(value.split())

    @field_validator("delivery_comment", "pickup_comment", "default_city", mode="before")
    @classmethod
    def normalize_optional_string(cls, value: str | None) -> str | None:
        if value is None:
            return value
        if isinstance(value, str):
            normalized_value = " ".join(value.strip().split())
            return normalized_value or None
        return value

    @field_validator("currency", mode="before")
    @classmethod
    def normalize_currency(cls, value: str | None) -> str | None:
        if value is None:
            return value
        if isinstance(value, str):
            return value.strip().upper()
        return value


class AdminDeliveryZoneListQueryParams(BaseModel):
    page: PaginationPage = Field(default=1, ge=1)
    limit: int = Field(default=50, ge=1, le=100)
    q: str | None = Field(default=None, min_length=1, max_length=100)
    city: str | None = Field(default=None, min_length=1, max_length=100)
    is_active: bool | None = None
    include_deleted: bool = False

    @model_validator(mode="after")
    def normalize_strings(self) -> "AdminDeliveryZoneListQueryParams":
        for field in ("q", "city"):
            value = getattr(self, field)
            if value is not None:
                value = value.strip()
                setattr(self, field, value or None)
        return self

    @property
    def offset(self) -> int:
        return (self.page - 1) * self.limit


class AdminDeliveryZoneCreateRequest(BaseModel):
    name: str = Field(min_length=1, max_length=255)
    city: str = Field(min_length=1, max_length=100)
    description: str | None = None
    delivery_price: MoneyAmount
    free_delivery_from: MoneyAmount | None = None
    min_order_amount: MoneyAmount
    is_active: bool = True
    sort_order: int = Field(default=0, le=2**31 - 1)

    @model_validator(mode="after")
    def normalize_and_validate(self) -> "AdminDeliveryZoneCreateRequest":
        self.name = self.name.strip()
        self.city = self.city.strip()
        if not self.name:
            raise ValueError("Название обязательно для заполнения")
        if not self.city:
            raise ValueError("Город обязателен для заполнения")
        if self.description is not None:
            self.description = self.description.strip() or None
        if self.delivery_price < 0:
            raise ValueError("Стоимость доставки не может быть отрицательной")
        if self.min_order_amount < 0:
            raise ValueError("Минимальная сумма заказа не может быть отрицательной")
        if self.free_delivery_from is not None and self.free_delivery_from < 0:
            raise ValueError("Сумма бесплатной доставки не может быть отрицательной")
        if self.sort_order < 0:
            raise ValueError("sort_order не может быть отрицательным")
        if self.free_delivery_from is not None and self.free_delivery_from < self.min_order_amount:
            raise ValueError("Сумма бесплатной доставки не может быть меньше минимальной суммы заказа")
        return self


class AdminDeliveryZoneUpdateRequest(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=255)
    city: str | None = Field(default=None, min_length=1, max_length=100)
    description: str | None = None
    delivery_price: MoneyAmount | None = None
    free_delivery_from: MoneyAmount | None = None
    min_order_amount: MoneyAmount | None = None
    is_active: bool | None = None
    sort_order: int | None = Field(default=None, le=2**31 - 1)

    @model_validator(mode="after")
    def normalize_and_validate(self) -> "AdminDeliveryZoneUpdateRequest":
        for field in ("name", "city", "delivery_price", "min_order_amount", "is_active", "sort_order"):
            if field in self.model_fields_set and getattr(self, field) is None:
                raise ValueError(f"{field} cannot be null")
        if self.name is not None:
            self.name = self.name.strip()
            if not self.name:
                raise ValueError("Название обязательно для заполнения")
        if self.city is not None:
            self.city = self.city.strip()
            if not self.city:
                raise ValueError("Город обязателен для заполнения")
        if self.description is not None:
            self.description = self.description.strip() or None
        if self.delivery_price is not None and self.delivery_price < 0:
            raise ValueError("Стоимость доставки не может быть отрицательной")
        if self.min_order_amount is not None and self.min_order_amount < 0:
            raise ValueError("Минимальная сумма заказа не может быть отрицательной")
        if self.free_delivery_from is not None and self.free_delivery_from < 0:
            raise ValueError("Сумма бесплатной доставки не может быть отрицательной")
        if self.sort_order is not None and self.sort_order < 0:
            raise ValueError("sort_order не может быть отрицательным")
        return self


class AdminDeliveryZoneResponse(BaseModel):
    id: int
    tariff_zone_id: int | None = Field(default=None, description="В списке зон — ID активной зоны, задающей тариф города")
    tariff_zone_name: str | None = Field(default=None, description="В списке зон — название зоны, задающей тариф города")
    name: str
    city: str
    description: str | None = None
    delivery_price: Decimal | None = None
    free_delivery_from: Decimal | None = None
    min_order_amount: Decimal | None = None
    is_active: bool
    is_deleted: bool
    sort_order: int
    created_at: datetime
    updated_at: datetime


class AdminDeliveryZoneListResponse(BaseModel):
    items: list[AdminDeliveryZoneResponse]
    cities: list[str]
    total: int
    page: int
    limit: int
    pages: int

    @classmethod
    def build(
        cls,
        *,
        items: list[AdminDeliveryZoneResponse],
        cities: list[str],
        total: int,
        page: int,
        limit: int,
    ) -> "AdminDeliveryZoneListResponse":
        return cls(
            items=items,
            cities=cities,
            total=total,
            page=page,
            limit=limit,
            pages=ceil(total / limit) if total else 0,
        )


class AdminPickupPointListQueryParams(BaseModel):
    page: PaginationPage = Field(default=1, ge=1)
    limit: int = Field(default=50, ge=1, le=100)
    q: str | None = Field(default=None, min_length=1, max_length=100)
    city: str | None = Field(default=None, min_length=1, max_length=100)
    is_active: bool | None = None
    include_deleted: bool = False

    @model_validator(mode="after")
    def normalize_strings(self) -> "AdminPickupPointListQueryParams":
        for field in ("q", "city"):
            value = getattr(self, field)
            if value is not None:
                value = value.strip()
                setattr(self, field, value or None)
        return self

    @property
    def offset(self) -> int:
        return (self.page - 1) * self.limit


class PickupPointHours(BaseModel):
    working_hours: str | None = Field(default=None, max_length=255)
    schedule: list[DayScheduleUpdateItem] | None = Field(default=None, min_length=7, max_length=7)

    @model_validator(mode="after")
    def normalize_hours(self) -> "PickupPointHours":
        if self.schedule is not None:
            if len({item.day for item in self.schedule}) != 7:
                raise ValueError("Укажите каждый день недели один раз")
            days = normalize_schedule([item.model_dump() for item in self.schedule])
            self.schedule = [DayScheduleUpdateItem(**day) for day in days]
            self.working_hours = format_schedule_summary(days)
        elif "schedule" in self.model_fields_set and "working_hours" not in self.model_fields_set:
            self.working_hours = None
        return self


class AdminPickupPointCreateRequest(PickupPointHours):
    external_1c_id: str | None = Field(default=None, min_length=1, max_length=100)
    name: str = Field(min_length=1, max_length=255)
    city: str = Field(min_length=1, max_length=100)
    address: str = Field(min_length=1, max_length=500)
    phone: str | None = Field(default=None, max_length=32)
    description: str | None = None
    latitude: Decimal | None = None
    longitude: Decimal | None = None
    is_active: bool = True
    sort_order: int = Field(default=0, le=2**31 - 1)

    @model_validator(mode="after")
    def normalize_and_validate(self) -> "AdminPickupPointCreateRequest":
        self.name = self.name.strip()
        self.city = self.city.strip()
        self.address = self.address.strip()
        if not self.name:
            raise ValueError("name обязателен")
        if not self.city:
            raise ValueError("city обязателен")
        if not self.address:
            raise ValueError("address обязателен")
        for field in ("working_hours", "phone", "description"):
            value = getattr(self, field)
            if value is not None:
                value = value.strip()
                setattr(self, field, value or None)
        if self.phone is not None and not self._is_valid_phone(self.phone):
            raise ValueError("Неверный формат телефона")
        if self.latitude is not None and not Decimal("-90") <= self.latitude <= Decimal("90"):
            raise ValueError("Неверные координаты")
        if self.longitude is not None and not Decimal("-180") <= self.longitude <= Decimal("180"):
            raise ValueError("Неверные координаты")
        if self.sort_order < 0:
            raise ValueError("sort_order не может быть отрицательным")
        return self

    @staticmethod
    def _is_valid_phone(phone: str) -> bool:
        normalized_phone = phone.replace(" ", "").replace("-", "").replace("(", "").replace(")", "")
        if normalized_phone.startswith("+"):
            normalized_phone = normalized_phone[1:]
        return normalized_phone.isdigit() and 10 <= len(normalized_phone) <= 15


class AdminPickupPointUpdateRequest(PickupPointHours):
    external_1c_id: str | None = Field(default=None, min_length=1, max_length=100)
    name: str | None = Field(default=None, min_length=1, max_length=255)
    city: str | None = Field(default=None, min_length=1, max_length=100)
    address: str | None = Field(default=None, min_length=1, max_length=500)
    phone: str | None = Field(default=None, max_length=32)
    description: str | None = None
    latitude: Decimal | None = None
    longitude: Decimal | None = None
    is_active: bool | None = None
    sort_order: int | None = Field(default=None, le=2**31 - 1)

    @model_validator(mode="after")
    def normalize_and_validate(self) -> "AdminPickupPointUpdateRequest":
        for field in ("name", "city", "address", "is_active", "sort_order"):
            if field in self.model_fields_set and getattr(self, field) is None:
                raise ValueError(f"{field} cannot be null")
        if self.name is not None:
            self.name = self.name.strip()
            if not self.name:
                raise ValueError("name обязателен")
        if self.city is not None:
            self.city = self.city.strip()
            if not self.city:
                raise ValueError("city обязателен")
        if self.address is not None:
            self.address = self.address.strip()
            if not self.address:
                raise ValueError("address обязателен")
        for field in ("working_hours", "phone", "description"):
            value = getattr(self, field)
            if value is not None:
                value = value.strip()
                setattr(self, field, value or None)
        if self.phone is not None and not AdminPickupPointCreateRequest._is_valid_phone(self.phone):
            raise ValueError("Неверный формат телефона")
        if self.latitude is not None and not Decimal("-90") <= self.latitude <= Decimal("90"):
            raise ValueError("Неверные координаты")
        if self.longitude is not None and not Decimal("-180") <= self.longitude <= Decimal("180"):
            raise ValueError("Неверные координаты")
        if self.sort_order is not None and self.sort_order < 0:
            raise ValueError("sort_order не может быть отрицательным")
        return self


class AdminPickupPointResponse(BaseModel):
    external_1c_id: str | None = Field(default=None, min_length=1, max_length=100)
    id: int
    name: str
    city: str
    address: str
    working_hours: str | None = None
    schedule: list[DayScheduleItem] | None = None
    phone: str | None = None
    description: str | None = None
    latitude: Decimal | None = None
    longitude: Decimal | None = None
    is_active: bool
    is_deleted: bool
    sort_order: int
    created_at: datetime
    updated_at: datetime


class AdminPickupPointListResponse(BaseModel):
    cities: list[str]
    items: list[AdminPickupPointResponse]
    total: int
    page: int
    limit: int
    pages: int

    @classmethod
    def build(
        cls,
        *,
        cities: list[str],
        items: list[AdminPickupPointResponse],
        total: int,
        page: int,
        limit: int,
    ) -> "AdminPickupPointListResponse":
        return cls(
            cities=cities,
            items=items,
            total=total,
            page=page,
            limit=limit,
            pages=ceil(total / limit) if total else 0,
        )


class DeliveryCalculateRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")

    city: str | None = Field(default=None, min_length=1, max_length=100)
    street: str | None = Field(default=None, min_length=1, max_length=150)
    house: str | None = Field(default=None, min_length=1, max_length=50)
    apartment: str | None = Field(default=None, max_length=50)
    order_amount: MoneyAmount = Field(
        default=Decimal("0"),
        ge=0,
        validation_alias=AliasChoices("order_amount", "cart_total"),
    )
    address_id: DatabaseId | None = Field(default=None, gt=0)
    delivery_type: Literal["delivery", "pickup"] = "delivery"
    pickup_point_id: DatabaseId | None = Field(default=None, gt=0)

    @field_validator("city", "street", "house", "apartment", mode="before")
    @classmethod
    def normalize_string(cls, value: str | None) -> str | None:
        return normalize_address_part(value)

    @model_validator(mode="after")
    def validate_address_fields(self) -> "DeliveryCalculateRequest":
        if self.delivery_type == "pickup":
            if self.pickup_point_id is None:
                raise ValueError("Укажите пункт самовывоза")
            return self
        if self.address_id is None and (self.city is None or self.street is None or self.house is None):
            raise ValueError("city, street и house обязательны, если address_id не передан")
        return self


class DeliveryZoneShortResponse(BaseModel):
    id: int
    name: str


class OrderWindow(BaseModel):
    is_open: bool
    opens_at: datetime | None = None
    closes_at: datetime | None = None
    message: str | None = None
    requires_slot: bool | None = None


class DeliveryCalculateResponse(BaseModel):
    order_window: OrderWindow | None = None
    available: bool
    delivery_price: Decimal | None = None
    free_delivery_from: Decimal | None = None
    amount_left_for_free_delivery: Decimal | None = None
    min_order_amount: Decimal | None = None
    zone: DeliveryZoneShortResponse | None = None
    message: str


class PickupPointListQueryParams(BaseModel):
    city: str | None = Field(default=None, max_length=100)
    only_active: bool = True
    limit: int = Field(default=50, ge=1, le=100)
    offset: PaginationOffset = Field(default=0, ge=0)

    @field_validator("city", mode="before")
    @classmethod
    def normalize_city(cls, value: str | None) -> str | None:
        return normalize_address_part(value)


class PickupPointResponse(BaseModel):
    id: int
    name: str
    city: str
    address: str
    working_hours: str | None = None
    schedule: list[DayScheduleItem] | None = None
    phone: str | None = None
    is_active: bool
    is_warehouse: bool = True
    latitude: Decimal | None = None
    longitude: Decimal | None = None


class PickupPointDetailResponse(PickupPointResponse):
    description: str | None = None


class PickupPointListResponse(BaseModel):
    items: list[PickupPointResponse]
    total: int
    limit: int
    offset: int


class DeliveryTimeSlotsQueryParams(BaseModel):
    date: date
    delivery_type: str = Field(pattern="^(delivery|pickup)$")
    pickup_point_id: DatabaseId | None = Field(default=None, gt=0)
    address_id: DatabaseId | None = Field(default=None, gt=0)
    city: str | None = Field(default=None, max_length=100)

    @field_validator("city", mode="before")
    @classmethod
    def normalize_slot_city(cls, value: str | None) -> str | None:
        return normalize_address_part(value)


class DeliveryTimeSlotResponse(BaseModel):
    id: int
    booking_closes_at: datetime | None = None
    start_time: str
    end_time: str
    label: str
    available: bool
    orders_limit: int | None = None
    orders_count: int | None = None
    reason: str | None = None


class DeliveryTimeSlotsResponse(BaseModel):
    date: date
    delivery_type: str
    items: list[DeliveryTimeSlotResponse]
