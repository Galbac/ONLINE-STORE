import re
from datetime import date
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, EmailStr, Field, PastDate, field_validator

from source.schemas.pydantic.auth import NewPassword
from source.schemas.pydantic.settings import AuthChannel, RegistrationMethod
from source.utils.user_profile import validate_email

Handle = Annotated[str, Field(pattern=r"^[a-zA-Z0-9_-]{32,64}$")]
Name = Annotated[str, Field(min_length=1, max_length=100, pattern=r"\S")]


def customer_phone(value: str) -> str:
    number = re.sub(r"[\s()\-]", "", value)
    if not re.fullmatch(r"(?:\+7|7|8)?[0-9]{10}", number):
        raise ValueError("Укажите российский номер телефона")
    return "+7" + number[-10:]


class AccessStart(BaseModel):
    channel: AuthChannel
    purpose: Literal["access", "recovery"]
    method: RegistrationMethod
    login: str = Field(min_length=3, max_length=255)

    @field_validator("login")
    @classmethod
    def normalize_contact(cls, value, info):
        return validate_email(value) if info.data.get("method") == "email" else customer_phone(value)


class AccessChallenge(BaseModel):
    challenge_id: Handle
    call_phone: str | None = None
    backup_call_phone: str | None = None
    expires_in: int
    resend_after_seconds: int = Field(ge=1)


class AccessConfirm(BaseModel):
    challenge_id: Handle
    code: str | None = Field(default=None, pattern=r"^[0-9]{6}$")


class ProfileEmailStart(BaseModel):
    email: EmailStr = Field(max_length=255)
    channel: AuthChannel = "app"


class ProfileEmailConfirmation(AccessConfirm):
    code: str = Field(pattern=r"^[0-9]{6}$")


class DeleteConfirmationStart(BaseModel):
    model_config = ConfigDict(extra="forbid")
    channel: AuthChannel = "app"


class DeleteConfirmationChallenge(AccessChallenge):
    verification_method: RegistrationMethod


class AccessNext(BaseModel):
    step: Literal["pending", "register", "bind", "recovery", "verified"]
    ticket: Handle | None = None


class AccessComplete(BaseModel):
    model_config = ConfigDict(extra="forbid")
    ticket: Handle
    name: Name | None = None
    surname: Name | None = None
    patronymic: Name | None = None
    birth_date: PastDate | None = Field(default=None, ge=date(1900, 1, 1))
    pickup_point_id: int | None = Field(default=None, gt=0)
    phone: str | None = None
    email: EmailStr | None = None
    password: NewPassword | None = None
    current_password: str | None = Field(default=None, min_length=1)
    agreed_to_privacy: bool = False
    marketing_consent: bool = False

    @field_validator("phone")
    @classmethod
    def normalize_phone(cls, value):
        return customer_phone(value) if value else None

    @field_validator("name", "surname", "patronymic")
    @classmethod
    def trim_name(cls, value):
        return value.strip() if value else None
