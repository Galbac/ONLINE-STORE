import pytest
from pydantic import ValidationError

from source.schemas.pydantic.admin_staff import AdminStaffCreateRequest
from source.schemas.pydantic.delivery import DeliveryCalculateRequest
from source.schemas.pydantic.order import AdminOrderCancelRequest, AdminOrderConfirmRequest, AdminOrderStatusUpdateRequest, AdminOrderUpdateRequest, OrderCancelRequest, OrderCreateRequest
from source.schemas.pydantic.notifications import AdminNotificationSettingsUpdateRequest, AdminTestEmailRequest, AdminTestTelegramRequest
from source.schemas.pydantic.profile import AddressCreateRequest, AddressUpdateRequest
from source.schemas.pydantic.user import AdminUserBlockRequest, AdminUserUnblockRequest
from source.schemas.pydantic import one_c


CASES = [
    *[(model, field, {"city": "Москва", "street": "Тестовая", "house": "1"})
      for model in (AddressCreateRequest, AddressUpdateRequest)
      for field in ("title", "city", "street", "house", "building", "apartment", "entrance", "floor", "intercom", "comment")],
    *[(AdminStaffCreateRequest, field, {"name": "Сотрудник", "phone": "+79990000001", "password": "StrongPassword123", "role": "manager"})
      for field in ("name", "phone")],
    *[(DeliveryCalculateRequest, field, {"city": "Москва", "street": "Тестовая", "house": "1"})
      for field in ("city", "street", "house", "apartment")],
    *[(OrderCreateRequest, field, {"customer_name": "Клиент", "customer_phone": "+79990000003", "delivery_type": "pickup", "pickup_point_id": 1, "payment_method": "online"})
      for field in ("customer_name", "customer_phone", "comment")],
    (OrderCancelRequest, "reason", {}),
    (AdminUserBlockRequest, "reason", {}),
    (AdminUserUnblockRequest, "reason", {}),
    *[(AdminOrderUpdateRequest, field, {}) for field in ("customer_name", "comment", "internal_comment")],
    (AdminOrderConfirmRequest, "comment", {}),
    (AdminOrderCancelRequest, "reason", {}),
    *[(AdminOrderStatusUpdateRequest, field, {"status": "assembling"}) for field in ("status", "comment")],
    *[(AdminNotificationSettingsUpdateRequest, field, {}) for field in ("email_from", "email_sender_name", "telegram_admin_chat_id")],
    *[(AdminTestEmailRequest, field, {"email": "audit@example.com"}) for field in ("subject", "message")],
    *[(AdminTestTelegramRequest, field, {}) for field in ("chat_id", "message")],
]


@pytest.mark.parametrize("model,field,base", CASES)
@pytest.mark.parametrize("invalid", [{"unexpected": "object"}, [], 123, True])
def test_invalid_json_type_is_validation_error_instead_of_exception_or_action(model, field, base, invalid):
    with pytest.raises(ValidationError) as exc:
        model.model_validate({**base, field: invalid})
    assert any(error["loc"][:1] == (field,) for error in exc.value.errors())


def test_null_required_order_phone_is_validation_error():
    with pytest.raises(ValidationError):
        OrderCreateRequest(delivery_type="pickup", pickup_point_id=1, payment_method="online", customer_name="Клиент", customer_phone=None)


@pytest.mark.parametrize("model", [AdminUserBlockRequest, AdminUserUnblockRequest])
def test_invalid_null_reason_is_rejected_while_omitted_reason_keeps_default(model):
    assert model().reason
    with pytest.raises(ValidationError):
        model(reason=None)


@pytest.mark.parametrize("model,base", [
    (OrderCreateRequest, {"delivery_type": "pickup", "pickup_point_id": 1, "payment_method": "online", "customer_name": "Клиент"}),
    (AdminOrderUpdateRequest, {}),
])
@pytest.mark.parametrize("phone", ["abc+79991234567", "+7+9991234567", "++79991234567", "1234", "1234567890123456", "٧٩٩٩١٢٣٤٥٦٧"])
def test_order_phone_rejects_letters_extra_plus_wrong_length_and_non_ascii_digits(model, base, phone):
    with pytest.raises(ValidationError):
        model.model_validate({**base, "customer_phone": phone})


@pytest.mark.parametrize("phone", ["+7 (999) 123-45-67", "8 (999) 123-45-67", "79991234567"])
def test_order_phone_accepts_formatting_and_normalizes_russian_prefix(phone):
    request = OrderCreateRequest(delivery_type="pickup", pickup_point_id=1, payment_method="online", customer_name="Клиент", customer_phone=phone)
    assert request.customer_phone == "+79991234567"


ONE_C_FIELDS = [
    (model, field)
    for name, model in vars(one_c).items()
    if name.startswith(("OneC", "AdminOneC")) and hasattr(model, "model_fields")
    for validator in model.__pydantic_decorators__.field_validators.values()
    if validator.info.mode == "before"
    for field in validator.info.fields
]


@pytest.mark.parametrize("model,field", ONE_C_FIELDS)
@pytest.mark.parametrize("invalid", [{"unexpected": "object"}, [], 123, True])
def test_one_c_string_fields_reject_invalid_types_before_import(model, field, invalid):
    with pytest.raises(ValidationError) as exc:
        model.model_validate({field: invalid})
    assert any(error["loc"][:1] == (field,) for error in exc.value.errors())
