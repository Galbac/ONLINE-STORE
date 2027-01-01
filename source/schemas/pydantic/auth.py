import re
from datetime import datetime
from typing import Annotated

from pydantic import AfterValidator, BaseModel, ConfigDict, EmailStr, Field, field_validator, model_validator
from pydantic import TypeAdapter

from source.db.models.choises.enum import UserRole
from source.schemas.pydantic.settings import AuthChannel, RegistrationMethod
from source.utils.user_profile import validate_phone


def validate_password_complexity(value: str) -> str:
    if not (any(map(str.isupper, value)) and any(map(str.islower, value)) and any(map(str.isdecimal, value))):
        raise ValueError("Пароль должен содержать заглавную и строчную буквы и цифру")
    return value


NewPassword = Annotated[str, Field(min_length=8), AfterValidator(validate_password_complexity)]


class SendRegisterOtpRequest(BaseModel):
    verification_method: RegistrationMethod = "email"
    email: EmailStr
    phone: str | None = None

    @field_validator("phone")
    @classmethod
    def validate_registration_phone(cls, value: str | None) -> str | None:
        return validate_phone(value) if value is not None else None


class SendRegisterOtpResponse(BaseModel):
    verification_method: RegistrationMethod = "email"
    call_phone: str | None = None
    backup_call_phone: str | None = None
    challenge_id: str | None = None
    message: str = "Код подтверждения отправлен на указанную почту"
    email: EmailStr
    expires_in: int = 300
    cooldown_seconds: int = 60


class RegisterCallStatusRequest(BaseModel):
    email: EmailStr
    phone: str = Field(min_length=5, max_length=32)
    challenge_id: str = Field(pattern=r"^[a-zA-Z0-9_-]{20,64}$")

    @field_validator("phone")
    @classmethod
    def validate_registration_phone(cls, value: str) -> str:
        return validate_phone(value)


class RegisterCallStatusResponse(BaseModel):
    confirmed: bool


class UserRegisterRequest(BaseModel):
    verification_method: RegistrationMethod = "email"
    challenge_id: str | None = Field(default=None, pattern=r"^[a-zA-Z0-9_-]{20,64}$")
    name: str = Field(min_length=2, max_length=100)
    phone: str = Field(min_length=5, max_length=32)
    email: EmailStr = Field(description="Электронная почта покупателя")
    password: NewPassword
    otp_code: str = Field(
        min_length=4,
        max_length=4,
        pattern=r"^([0-9]{4}|call)$",
        description="Четыре цифры из письма или СМС, либо call для проверки звонка",
    )
    agreed_to_privacy: bool = Field(
        default=True,
        description="Согласие с политикой конфиденциальности и офертой (152-ФЗ)",
    )
    marketing_consent: bool = Field(
        default=False,
        description="Добровольное согласие на получение рекламных рассылок и акций (38-ФЗ)",
    )

    @model_validator(mode="after")
    def check_verification_method(self):
        if self.verification_method == "call":
            if self.otp_code != "call" or not self.challenge_id:
                raise ValueError("Запросите номер для звонка")
        elif self.otp_code == "call":
            raise ValueError("Введите четыре цифры кода")
        return self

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
    channel: AuthChannel = "website"
    login: str = Field(min_length=3, max_length=255)
    password: str = Field(min_length=1)


class LogoutRequest(BaseModel):
    refresh_token: str = Field(min_length=1)


class RefreshTokenRequest(BaseModel):
    refresh_token: str = Field(min_length=1)


class ForgotPasswordRequest(BaseModel):
    channel: AuthChannel = "website"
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
    new_password: NewPassword
    new_password_confirm: str = Field(min_length=8)

    @model_validator(mode="after")
    def validate_passwords_match(self) -> "ResetPasswordRequest":
        if self.new_password != self.new_password_confirm:
            raise ValueError("Пароли не совпадают")
        return self


class ChangePasswordRequest(BaseModel):
    current_password: str | None = Field(default=None, min_length=1)
    new_password: NewPassword
    new_password_confirm: str = Field(min_length=8)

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
