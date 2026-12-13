from decimal import Decimal
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, SecretStr, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class OneCBridgeSettings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="ONE_C_BRIDGE_", env_file=".env", extra="ignore")

    database_path: str = r"D:\TorgPred7_TEST"
    token: SecretStr
    user: str
    password: SecretStr = SecretStr("")
    warehouse_id: UUID
    price_type_id: UUID
    company_id: UUID
    order_template_id: UUID | None = None
    delivery_service_id: UUID | None = None
    writes_enabled: bool = False
    allow_production_database: bool = False
    site_key: str = Field(default="grocery", pattern=r"^[a-z0-9]{1,8}$")
    max_products: int = Field(default=10000, ge=1, le=50000)
    product_ids: list[UUID] = Field(default_factory=list, max_length=50000)
    weight_step: Decimal = Field(default=Decimal("0.100"), gt=0, decimal_places=3)
    weight_min_quantity: Decimal = Field(default=Decimal("0.100"), gt=0, decimal_places=3)

    @model_validator(mode="after")
    def validate_access(self):
        if len(self.token.get_secret_value()) < 32:
            raise ValueError("Токен обмена должен содержать не менее 32 символов")
        if self.writes_enabled and self.order_template_id is None:
            raise ValueError("Для записи заказов нужен проверенный шаблон заказа 1С")
        return self


class OneCAvailabilityItem(BaseModel):
    model_config = ConfigDict(extra="forbid")

    product_external_1c_id: UUID
    quantity: Decimal = Field(gt=0, max_digits=12, decimal_places=3)
    price: Decimal = Field(ge=0, max_digits=12, decimal_places=2)
    unit: str | None = Field(default=None, max_length=20)


class OneCAvailabilityRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    warehouse_external_1c_id: UUID
    items: list[OneCAvailabilityItem] = Field(min_length=1, max_length=200)

    @model_validator(mode="after")
    def no_duplicate_products(self):
        ids = [item.product_external_1c_id for item in self.items]
        if len(ids) != len(set(ids)):
            raise ValueError("В запросе повторяется товар")
        return self


class OneCAvailabilityIssue(BaseModel):
    product_external_1c_id: UUID
    reason: Literal["unavailable", "price_changed", "insufficient_stock", "invalid_quantity"]
    available_quantity: Decimal = Field(ge=0, max_digits=12, decimal_places=3)
    current_price: Decimal | None = Field(default=None, ge=0, max_digits=12, decimal_places=2)


class OneCAvailabilityResponse(BaseModel):
    available: bool
    issues: list[OneCAvailabilityIssue]


class OneCBridgeOrderResponse(BaseModel):
    external_1c_id: str
    reservation_external_1c_id: str | None = None
    status: Literal["reserved", "cancelled"]
