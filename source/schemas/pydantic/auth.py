import re
from datetime import datetime

from pydantic import BaseModel, ConfigDict, EmailStr, Field, field_validator, model_validator
from pydantic import TypeAdapter

from source.db.models.choises.enum import UserRole
from source.utils.user_profile import validate_phone


class SendRegisterOtpRequest(BaseModel):
    email: EmailStr
    phone: str | None = None

    @field_validator("phone")
    @classmethod
    def validate_registration_phone(cls, value: str | None) -> str | None:
        return validate_phone(value) if value is not None else None


class SendRegisterOtpResponse(BaseModel):
    message: str = "Код подтверждения отправлен на указанную почту"
    email: EmailStr
    expires_in: int = 600
    cooldown_seconds: int = 60


class UserRegisterRequest(BaseModel):
    name: str = Field(min_length=2, max_length=100)
    phone: str = Field(min_length=5, max_length=32)
    email: EmailStr = Field(description="Электронная почта (обязательно для подтверждения через OTP)")
    password: str = Field(min_length=8)
    otp_code: str = Field(
        min_length=4,
        max_length=4,
        pattern=r"^\d{4}$",
        description="4-значный OTP код подтверждения email",
    )
    agreed_to_privacy: bool = Field(
        default=True,
        description="Согласие с политикой конфиденциальности и офертой (152-ФЗ)",
    )
    marketing_consent: bool = Field(
        default=False,
        description="Добровольное согласие на получение рекламных рассылок и акций (38-ФЗ)",
    )

    @field_validator("name", "phone", mode="before")
    @classmethod
    def strip_registration_strings(cls, value: str) -> str:
        return value.strip() if isinstance(value, str) else value

    @field_validator("phone")
    @classmethod
    def validate_registration_phone(cls, value: str) -> str:
        return validate_phone(value)

    @field_validator("agreed_to_privacy")
    @classmethod
    def validate_agreed_to_privacy(cls, value: bool) -> bool:
        if not value:
            raise ValueError("Необходимо дать согласие на обработку персональных данных (152-ФЗ)")
        return value


class UserLoginRequest(BaseModel):
    login: str = Field(min_length=3, max_length=255)
    password: str = Field(min_length=1)


class LogoutRequest(BaseModel):
    refresh_token: str = Field(min_length=1)


class RefreshTokenRequest(BaseModel):
    refresh_token: str = Field(min_length=1)


class ForgotPasswordRequest(BaseModel):
    login: str = Field(min_length=3, max_length=255)

    @field_validator("login")
    @classmethod
    def validate_login(cls, value: str) -> str:
        login = value.strip()
        if not login:
            raise ValueError("Логин обязателен для заполнения")

        if "@" in login:
            TypeAdapter(EmailStr).validate_python(login)
            return login.lower()

        if re.fullmatch(r"\+?\d{5,15}", login) is None:
            raise ValueError("Логин должен быть корректным email или номером телефона")
        return login


class ResetPasswordRequest(BaseModel):
    token: str = Field(min_length=1)
    new_password: str = Field(min_length=8)
    new_password_confirm: str = Field(min_length=8)

    @field_validator("new_password")
    @classmethod
    def validate_password_complexity(cls, value: str) -> str:
        has_upper = any(char.isupper() for char in value)
        has_lower = any(char.islower() for char in value)
        has_digit = any(char.isdigit() for char in value)
        if not (has_upper and has_lower and has_digit):
            raise ValueError("Пароль слишком слабый")
        return value

    @model_validator(mode="after")
    def validate_passwords_match(self) -> "ResetPasswordRequest":
        if self.new_password != self.new_password_confirm:
            raise ValueError("Пароли не совпадают")
        return self


class ChangePasswordRequest(BaseModel):
    current_password: str = Field(min_length=1)
    new_password: str = Field(min_length=8)
    new_password_confirm: str = Field(min_length=8)

    @field_validator("new_password")
    @classmethod
    def validate_password_complexity(cls, value: str) -> str:
        has_upper = any(char.isupper() for char in value)
        has_lower = any(char.islower() for char in value)
        has_digit = any(char.isdigit() for char in value)
        if not (has_upper and has_lower and has_digit):
            raise ValueError("Пароль слишком слабый")
        return value

    @model_validator(mode="after")
    def validate_passwords_match(self) -> "ChangePasswordRequest":
        if self.new_password != self.new_password_confirm:
            raise ValueError("Пароли не совпадают")
        return self


class MessageResponse(BaseModel):
    message: str


class UserShortResponse(BaseModel):
    id: int
    name: str
    phone: str
    email: EmailStr | None
    role: UserRole
    is_active: bool

    model_config = ConfigDict(from_attributes=True)


class UserResponse(UserShortResponse):
    pass


class RegisterAuthResponse(UserShortResponse):
    access_token: str
    refresh_token: str
    token_type: str = "bearer"


class AuthResponse(BaseModel):
    user: UserShortResponse
    access_token: str
    refresh_token: str
    token_type: str = "bearer"


class TokenPairResponse(BaseModel):
    access_token: str
    refresh_token: str
    token_type: str = "bearer"


class CurrentUserResponse(BaseModel):
    id: int
    name: str
    phone: str
    email: EmailStr | None
    role: UserRole
    permissions: list[str]
    is_active: bool
    is_verified: bool = False
    created_at: datetime
