import asyncio
import json

import pytest
from fastapi.exceptions import RequestValidationError
from pydantic import TypeAdapter, ValidationError

from main import validation_exception_handler
from source.schemas.pydantic.constraints import DatabaseId, MoneyAmount, ProductQuantity
from source.utils.user_profile import validate_email
from source.utils.validation import format_validation_error_message


@pytest.mark.parametrize(
    ("field", "amount", "expected"),
    [
        (MoneyAmount, "0.001", "не более 2 знаков после запятой"),
        (MoneyAmount, "10000000000.00", "не более 10 цифр до запятой"),
        (MoneyAmount, "1234567890123", "не более 12 цифр всего"),
        (MoneyAmount, "NaN", "должно быть конечным числом"),
        (ProductQuantity, "0.0001", "не более 3 знаков после запятой"),
        (DatabaseId, 0, "должно быть больше или равно 1"),
        (DatabaseId, 2**63, f"должно быть меньше или равно {2**63 - 1}"),
    ],
)
def test_localized_numeric_limits(field, amount, expected):
    with pytest.raises(ValidationError) as error:
        TypeAdapter(field).validate_python(amount)
    assert format_validation_error_message(error.value.errors()[0]["msg"]) == expected


def test_exclusive_limits_are_still_strict():
    assert format_validation_error_message("Input should be greater than 0") == "должно быть больше 0"
    assert format_validation_error_message("Input should be less than 1.5") == "должно быть меньше 1.5"


def test_cart_shelf_error_mentions_the_affected_cart():
    from source.schemas.pydantic.settings import AdminSettingsUpdateRequest

    with pytest.raises(ValidationError) as error:
        AdminSettingsUpdateRequest(mobile_home={"empty_cart_shelf": "wrong"})
    response = asyncio.run(validation_exception_handler(None, RequestValidationError(error.value.errors())))
    payload = json.loads(response.body)
    assert response.status_code == 400
    assert "Рекомендации в пустой корзине" in payload["message"]
    assert "товары со скидкой" in payload["message"]


def test_settings_error_shows_translated_field_and_limit():
    error = RequestValidationError([{
        "type": "decimal_max_places",
        "loc": ("body", "min_order_amount"),
        "msg": "Decimal input should have no more than 2 decimal places",
        "input": "1.005",
    }])
    response = asyncio.run(validation_exception_handler(None, error))
    payload = json.loads(response.body)
    assert response.status_code == 400
    assert payload["message"] == "Поле «Минимальная сумма заказа»: не более 2 знаков после запятой"
    assert payload["detail"][0]["loc"] == ["body", "min_order_amount"]
    assert "input" not in payload["detail"][0]


@pytest.mark.parametrize(
    ("email", "reason"),
    [
        ("client@local", "домен"),
        ("user@", "домен"),
        ("@example.com", "перед символом @"),
        ("user", "отсутствует"),
    ],
)
def test_invalid_email_explains_the_part_to_correct(email, reason):
    from pydantic import EmailStr

    with pytest.raises(ValidationError) as error:
        TypeAdapter(EmailStr).validate_python(email)
    assert reason in format_validation_error_message(error.value.errors()[0]["msg"])
    with pytest.raises(ValueError, match=reason):
        validate_email(email)
