from types import SimpleNamespace
from decimal import Decimal
from unittest.mock import AsyncMock

import pytest

from source.config.settings import settings
from source.errors.auth import OrderActivePaymentCancellationError, OrderPaidCancellationRequiresManagerError
from source.tests.unit.services.test_admin_order_service import build_order, cancel_order as cancel_admin_order
from source.repositories.refund import RefundRepository
from source.services.payment import PaymentProviderService, PaymentService
from source.tests.unit.services.test_order_service import build_order_detail, execute_cancel_order


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["pending", "waiting_for_capture", "authorized"])
@pytest.mark.parametrize("actor", ["customer", "admin"])
async def test_order_cancellation_requires_active_payment_to_be_voided_first(status, actor):
    order = build_order_detail() if actor == "customer" else build_order(order_id=101, order_number="ORD-000101", status="confirmed")
    order.status = "confirmed"
    order.payment_status = "unpaid" if status == "pending" else "authorized"
    payment = SimpleNamespace(id=9, status=status, provider="yookassa")
    cancel = execute_cancel_order if actor == "customer" else cancel_admin_order
    with pytest.raises(OrderActivePaymentCancellationError):
        await cancel(order=order, payment=payment)
    assert order.status == "confirmed"


@pytest.mark.asyncio
@pytest.mark.parametrize("method", ["online", "sbp", "on_delivery"])
@pytest.mark.parametrize("payment_status", ["paid", "partial_refunded"])
async def test_captured_online_order_cannot_bypass_manual_refund_policy(monkeypatch, method, payment_status):
    monkeypatch.setattr(settings.payments, "auto_refund_enabled", False)
    order = build_order_detail()
    order.status = "new"
    order.payment_method = method
    order.payment_status = payment_status
    with pytest.raises(OrderPaidCancellationRequiresManagerError):
        await execute_cancel_order(order=order, payment=SimpleNamespace(id=9, provider="yookassa"))
    assert order.status == "new"
    assert order.payment_status == payment_status


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["pending", "succeeded"])
async def test_cancellation_refunds_only_the_unreserved_remaining_amount(monkeypatch, status):
    refund = AsyncMock(return_value=SimpleNamespace(status=status, provider_refund_id="refund-remainder"))
    create = AsyncMock()
    monkeypatch.setattr(PaymentProviderService, "refund_payment", refund)
    monkeypatch.setattr(RefundRepository, "sum_refunded_by_payment_id", AsyncMock(return_value=Decimal("1500")))
    monkeypatch.setattr(RefundRepository, "sum_succeeded_by_payment_id", AsyncMock(return_value=Decimal("5000")))
    monkeypatch.setattr(RefundRepository, "create", create)
    order = SimpleNamespace(payment_status="partial_refunded")
    payment = SimpleNamespace(id=9, amount=Decimal("5000"), currency="RUB", provider_payment_id="captured")
    session = SimpleNamespace(flush=AsyncMock())
    await PaymentService().create_refund_request(order=order, session=session, payment=payment)
    assert refund.await_args.kwargs["amount"] == Decimal("3500")
    assert create.await_args.kwargs["amount"] == Decimal("3500")
    assert payment.refund_status == ("refunded" if status == "succeeded" else "pending")
    assert order.payment_status == ("refunded" if status == "succeeded" else "partial_refunded")


@pytest.mark.asyncio
@pytest.mark.parametrize("method", ["online", "sbp"])
@pytest.mark.parametrize("payment_status", ["paid", "partial_refunded"])
async def test_captured_order_requests_remaining_refund_when_enabled(monkeypatch, method, payment_status):
    monkeypatch.setattr(settings.payments, "auto_refund_enabled", True)
    order = build_order_detail()
    order.status = "new"
    order.payment_method = method
    order.payment_status = payment_status
    payment = SimpleNamespace(id=9, provider="yookassa")
    service = SimpleNamespace(create_refund_request=AsyncMock())
    result = await execute_cancel_order(order=order, payment=payment, payment_service=service)
    service.create_refund_request.assert_awaited_once()
    assert service.create_refund_request.await_args.kwargs["payment"] is payment
    assert result.order.status == "cancelled"
    assert result.commiter.committed is True


@pytest.mark.asyncio
@pytest.mark.parametrize("method,provider", [("online", "robokassa"), ("sbp", "robokassa"), ("on_delivery", None)])
async def test_captured_order_without_supported_automatic_refund_requires_manager(monkeypatch, method, provider):
    monkeypatch.setattr(settings.payments, "auto_refund_enabled", True)
    order = build_order_detail()
    order.status = "new"
    order.payment_method = method
    order.payment_status = "paid"
    service = SimpleNamespace(create_refund_request=AsyncMock())
    with pytest.raises(OrderPaidCancellationRequiresManagerError):
        await execute_cancel_order(order=order, payment=SimpleNamespace(id=9, provider=provider), payment_service=service)
    service.create_refund_request.assert_not_awaited()
    assert order.status == "new"
