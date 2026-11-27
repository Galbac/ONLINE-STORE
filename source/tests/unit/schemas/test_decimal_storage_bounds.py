from decimal import Decimal

import pytest
from pydantic import ValidationError

from source.schemas.pydantic.admin_product import AdminProductUpdateRequest, ProductStockUpdateRequest
from source.schemas.pydantic.cart import CartItemUpdateRequest
from source.schemas.pydantic.delivery import AdminDeliverySettingsUpdateRequest, AdminDeliveryZoneUpdateRequest
from source.schemas.pydantic.discount import AdminDiscountUpdateRequest
from source.schemas.pydantic.payment import PaymentConfirmRequest, PaymentRefundRequest
from source.schemas.pydantic.promo_code import AdminPromoCodeUpdateRequest


CASES = [
    *[(AdminProductUpdateRequest, field, places) for field, places in [
        ("price", 2), ("old_price", 2), ("stock_quantity", 3), ("min_quantity", 3), ("low_stock_threshold", 3),
    ]],
    (ProductStockUpdateRequest, "stock_quantity", 3),
    (CartItemUpdateRequest, "quantity", 3),
    (PaymentConfirmRequest, "amount", 2),
    (PaymentRefundRequest, "amount", 2),
    (AdminDiscountUpdateRequest, "discount_value", 2),
    *[(AdminPromoCodeUpdateRequest, field, 2) for field in ("discount_value", "min_order_amount", "max_discount_amount")],
    *[(AdminDeliveryZoneUpdateRequest, field, 2) for field in ("delivery_price", "min_order_amount", "free_delivery_from")],
    *[(AdminDeliverySettingsUpdateRequest, field, 2) for field in ("base_delivery_price", "min_order_amount", "free_delivery_from")],
]


@pytest.mark.parametrize("model,field,places", CASES)
@pytest.mark.parametrize("invalid", ["9" * 80, "0.0001", "NaN", "Infinity"])
def test_numeric_input_that_cannot_be_stored_is_rejected(model, field, places, invalid):
    with pytest.raises(ValidationError) as exc:
        model.model_validate({field: invalid})
    assert any(error["loc"][:1] == (field,) for error in exc.value.errors())


@pytest.mark.parametrize("model,field,places", CASES)
def test_decimal_storage_boundaries_keep_exact_values(model, field, places):
    value = Decimal("9" * (12 - places) + "." + "9" * places)
    result = model.model_validate({field: value})
    assert getattr(result, field) == value
