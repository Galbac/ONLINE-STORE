from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from source.errors.auth import OrderStatusTransitionError
from source.services import assembly_payment as assembly


@pytest.fixture
def pickup(monkeypatch):
    order = SimpleNamespace(
        id=42, user_id=8, fulfilling_store_id=5, payment_method="on_delivery", payment_status="unpaid",
        final_price=Decimal("1889.75"), subtotal=Decimal("2099.72"),
        discount_amount=Decimal("209.97"), delivery_price=Decimal("0"),
    )
    line = SimpleNamespace(
        id=4, product_id=33, product_type="weight", quantity=Decimal("2.8"),
        price=Decimal("674.91"), old_price=Decimal("749.90"), total_price=order.subtotal,
        final_price=order.final_price, discount_amount=order.discount_amount,
    )
    monkeypatch.setattr(assembly.PaymentRepository, "get_by_order_id", AsyncMock(return_value=None))
    monkeypatch.setattr(assembly.OrderItemRepository, "get_by_order_id", AsyncMock(return_value=[line]))
    monkeypatch.setattr(assembly.ProductRepository, "get_by_ids", AsyncMock(return_value=[SimpleNamespace(id=33)]))
    monkeypatch.setattr(assembly.StockService, "release_reserved_items", AsyncMock())
    monkeypatch.setattr(assembly.PaymentCacheService, "invalidate_detail", AsyncMock())
    monkeypatch.setattr(assembly.ProductCacheService, "invalidate_by_stock_changes", AsyncMock())
    monkeypatch.setattr(assembly.tbank, "capture", AsyncMock(side_effect=AssertionError("unexpected capture")))
    monkeypatch.setattr(assembly.tbank, "refund", AsyncMock(side_effect=AssertionError("unexpected refund")))
    return order, line


@pytest.mark.asyncio
async def test_weigh_before_payment_at_pickup(pickup):
    order, line = pickup
    result = await assembly.settle_assembly(AsyncMock(), order, {4: Decimal("2.745")})
    assert order.payment_status == "unpaid"
    assert line.quantity == Decimal("2.745")
    assert order.final_price == line.final_price == Decimal("1852.63")
    assert order.subtotal == line.total_price == Decimal("2058.48")
    assert order.discount_amount == line.discount_amount == Decimal("205.85")
    release = assembly.StockService.release_reserved_items
    release.assert_awaited_once()
    assert release.call_args.kwargs["store_id"] == 5
    assert release.call_args.kwargs["order_items"] == [assembly.ReleasedQuantity(33, Decimal("0.055"))]
    await assembly.invalidate_settlement(AsyncMock(), order, result)
    assembly.PaymentCacheService.invalidate_detail.assert_not_awaited()
    assembly.ProductCacheService.invalidate_by_stock_changes.assert_awaited_once()
    assert await assembly.settle_assembly(AsyncMock(), order, {4: Decimal("2.745")}) is None
    release.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize(("method", "status", "has_payment", "weight"), [
    ("on_delivery", "paid", False, "2.745"),
    ("on_delivery", "unpaid", True, "2.745"),
    ("online", "unpaid", False, "2.745"),
    ("on_delivery", "unpaid", False, "2.801"),
    ("on_delivery", "unpaid", False, "0"),
])
async def test_reject_unexpected_settlement(pickup, method, status, has_payment, weight):
    order, line = pickup
    order.payment_method, order.payment_status = method, status
    if has_payment:
        assembly.PaymentRepository.get_by_order_id.return_value = SimpleNamespace(provider="tbank", provider_payment_id=None)
    with pytest.raises(OrderStatusTransitionError):
        await assembly.settle_assembly(AsyncMock(), order, {4: Decimal(weight)})
    assert line.quantity == Decimal("2.8")
    assert order.final_price == Decimal("1889.75")
    assembly.StockService.release_reserved_items.assert_not_awaited()
