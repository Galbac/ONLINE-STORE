import json
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from source.api.api_v1.views.orders import create_order
from source.errors.auth import CartEmptyError, OrderUnavailableItemsError
from source.schemas.pydantic.order import OrderCreateRequest


@pytest.mark.asyncio
@pytest.mark.parametrize("available", [None, "0.000", "1.250"])
async def test_checkout_stock_conflict_is_distinct_from_empty_cart(available):
    service = AsyncMock()
    service.create_order.side_effect = CartEmptyError() if available is None else OrderUnavailableItemsError([{
        "product_id": 2, "name": "Яблоки", "reason": "Недостаточно товара в магазине",
        "requested_quantity": Decimal("3.000"), "available_quantity": Decimal(available),
    }])
    response = await create_order.__dishka_orig_func__(
        request=SimpleNamespace(client=None, headers={}),
        body=OrderCreateRequest(
            delivery_type="pickup",
            pickup_point_id=1,
            payment_method="on_delivery",
            customer_name="Тестовый покупатель",
            customer_phone="+79990000003",
        ),
        current_user=SimpleNamespace(id=1), idempotency_key=None, order_service=service,
    )
    data = json.loads(response.body)
    if available is None:
        assert response.status_code == 400
        assert data["code"] == "EMPTY_CART"
    else:
        assert response.status_code == 409
        assert data["code"] == "UNAVAILABLE_ITEMS"
        assert data["items"][0]["product_id"] == 2
        assert data["items"][0]["requested_quantity"] == 3
        assert data["items"][0]["available_quantity"] == float(available)
