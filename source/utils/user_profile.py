import re

from pydantic import EmailStr, TypeAdapter, ValidationError

from source.utils.validation import format_validation_error_message


def normalize_phone(phone: str) -> str:
    return phone.strip()


def validate_phone(phone: str) -> str:
    normalized_phone = normalize_phone(phone)
    if re.fullmatch(r"\+?\d{5,15}", normalized_phone) is None:
        raise ValueError("Неверный формат телефона")
    return normalized_phone


def normalize_email(email: str | EmailStr) -> str:
    return str(email).strip().lower()


def validate_email(email: str) -> str:
    normalized_email = normalize_email(email)
    try:
        TypeAdapter(EmailStr).validate_python(normalized_email)
    except ValidationError as err:
        reason = format_validation_error_message(err.errors()[0]["msg"])
        message = "Некорректный адрес электронной почты"
        if reason != message.lower():
            message += f": {reason}"
        raise ValueError(message) from err
    return normalized_email
