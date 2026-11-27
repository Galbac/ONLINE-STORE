from pydantic import BaseModel, ConfigDict, EmailStr, Field, field_validator, model_validator

from source.utils.order import normalize_phone


class StockAlertSubscribeRequest(BaseModel):
    model_config = ConfigDict(json_schema_extra={"anyOf": [
        {"required": ["email"], "properties": {"email": {"type": "string"}}},
        {"required": ["phone"], "properties": {"phone": {"type": "string"}}},
    ]})
    email: EmailStr | None = None
    phone: str | None = Field(default=None, max_length=50)

    @field_validator("phone", mode="before")
    @classmethod
    def normalize_contact_phone(cls, value):
        if value is None or not isinstance(value, str):
            return value
        return normalize_phone(value) if value.strip() else None

    @model_validator(mode="after")
    def require_contact(self):
        if not self.email and not self.phone:
            raise ValueError("Укажите email или телефон для уведомления")
        return self


class StockAlertSubscribeResponse(BaseModel):
    message: str
    product_id: int
    is_subscribed: bool = True
