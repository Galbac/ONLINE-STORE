import asyncio
import json
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from main import app, calculated_amount_exception_handler
from source.errors.auth import CalculatedAmountLimitError
from source.repositories.cart_item import CartItemRepository
from source.services.stock import StockService
from source.utils.money import validate_calculated_amount
from source.utils.order import calculate_order_totals


@pytest.mark.parametrize("amount", ["0", "0.001", "9999999999.99", "-9999999999.99"])
def test_calculated_money_at_storage_boundary_is_preserved(amount):
    value = Decimal(amount)
    assert validate_calculated_amount(value) == value


@pytest.mark.parametrize("amount", ["10000000000", "9999999999.991", "-10000000000", "NaN", "Infinity"])
def test_calculated_money_overflow_is_rejected(amount):
    with pytest.raises(CalculatedAmountLimitError):
        validate_calculated_amount(Decimal(amount))


@pytest.mark.parametrize("subtotal,delivery", [("10000000000", "0"), ("9999999999.99", "0.01")])
def test_order_total_rejects_aggregate_or_delivery_overflow(subtotal, delivery):
    with pytest.raises(CalculatedAmountLimitError):
        calculate_order_totals(subtotal=Decimal(subtotal), discount_amount=Decimal(0),
                               promo_discount_amount=Decimal(0), delivery_price=Decimal(delivery))


@pytest.mark.asyncio
@pytest.mark.parametrize("operation,existing", [("create", False), ("update_quantity", True), ("create_or_update", False), ("create_or_update", True)])
async def test_cart_rejects_computed_overflow_before_mutation_or_flush(operation, existing):
    repository = CartItemRepository()
    item = SimpleNamespace(quantity=Decimal(1), name="Original", total_price=Decimal("9999999999.99"))
    result = Mock()
    result.scalar_one_or_none.return_value = item if existing else None
    session = SimpleNamespace(execute=AsyncMock(return_value=result), add=Mock(), flush=AsyncMock(), refresh=AsyncMock())
    product = SimpleNamespace(id=1, name="Changed", unit="шт", price=Decimal("9999999999.99"))
    kwargs = dict(session=session, product=product, quantity=Decimal(1 if operation == "create_or_update" and existing else 2))
    kwargs.update({"cart_item": item} if operation == "update_quantity" else {"cart_id": 1})
    with pytest.raises(CalculatedAmountLimitError):
        await getattr(repository, operation)(**kwargs)
    session.flush.assert_not_awaited()
    session.add.assert_not_called()
    assert item.quantity == 1 and item.name == "Original"


def test_cumulative_stock_increase_cannot_overflow_database():
    service = StockService()
    assert service.calculate_new_stock(current_stock=Decimal("999999998.999"), quantity=Decimal(1), operation="increase") == Decimal("999999999.999")
    with pytest.raises(ValueError, match="допустимый предел"):
        service.calculate_new_stock(current_stock=Decimal("999999999.999"), quantity=Decimal("0.001"), operation="increase")


def test_computed_amount_error_has_registered_safe_http_response():
    assert app.exception_handlers[CalculatedAmountLimitError] is calculated_amount_exception_handler
    response = asyncio.run(calculated_amount_exception_handler(None, CalculatedAmountLimitError()))
    assert response.status_code == 400
    assert "Уменьшите количество" in json.loads(response.body)["detail"]
