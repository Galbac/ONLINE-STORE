import pytest
from pydantic import ValidationError

from source.schemas.pydantic.auth import SendRegisterOtpRequest, UserRegisterRequest


def payload(schema):
    result = dict(email="test@example.com")
    if schema is UserRegisterRequest:
        result.update(name="Иван", password=" AbCd1234 ", otp_code="1234")
    return result


@pytest.mark.parametrize("schema", [SendRegisterOtpRequest, UserRegisterRequest])
@pytest.mark.parametrize("phone", ["letters", "+7 bad", "1234", "1" * 16, 1234567])
def test_registration_phone_uses_the_same_format_as_profile(schema, phone):
    with pytest.raises(ValidationError):
        schema(phone=phone, **payload(schema))


@pytest.mark.parametrize("schema", [SendRegisterOtpRequest, UserRegisterRequest])
def test_registration_trims_phone_without_changing_password(schema):
    result = schema(phone="  +79995551234  ", **payload(schema))
    assert result.phone == "+79995551234"
    if schema is UserRegisterRequest:
        assert result.password == " AbCd1234 "


@pytest.mark.parametrize("name", ["  ", " a ", "a"])
def test_registration_name_cannot_be_empty_after_trimming(name):
    data = {**payload(UserRegisterRequest), "name": name}
    with pytest.raises(ValidationError):
        UserRegisterRequest(phone="+79995551234", **data)
