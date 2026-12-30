from datetime import datetime
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock
import hashlib
import hmac
import json

import pytest
from source.errors.auth import (
    OrderAccessDeniedError,
    OrderAlreadyPaidError,
    OrderPaymentMethodNotOnlineError,
    PaymentAlreadyConfirmedError,
    PaymentAlreadyPaidError,
    PaymentCancellationStatusNotAllowedError,
    PaymentAccessDeniedError,
    PaymentConfirmationNotSupportedError,
    PaymentConfirmationStatusNotAllowedError,
    PaymentConfirmationAmountMismatchError,
    PaymentNotFoundError,
    PaymentProviderCancelError,
    PaymentProviderCreateError,
    InvalidPaymentWebhookSignatureError,
    PaymentNotPaidError,
    RefundAmountExceedsAvailableError,
)
from source.config.settings import settings
from source.api.dependencies import require_admin_or_manager
from source.db.models.choises.enum import UserRole
from source.services.order import OrderService
from source.services.payment import PaymentProviderService, PaymentService, ProviderPayment, ProviderPaymentStatus
from source.services.payment_webhook import PaymentWebhookService


class FakeCommiter:
    def __init__(self) -> None:
        self.committed = False
        self.rolled_back = False

    async def commit(self) -> None:
        self.committed = True

    async def rollback(self) -> None:
        self.rolled_back = True


class FakeOrderRepository:
    def __init__(self, order) -> None:
        self.order = order
        self.updated_payment_status = None
        self.updated_status = None

    async def get_by_id(self, *, session, order_id: int):
        return self.order if self.order is not None and self.order.id == order_id else None

    async def update_payment_status(self, *, session, order, payment_status: str):
        order.payment_status = payment_status
        self.updated_payment_status = payment_status
        return order

    async def update_status(self, *, session, order, status: str):
        order.status = status
        self.updated_status = status
        return order


class FakePaymentRepository:
    def __init__(self, active_payment=None, payment=None) -> None:
        self.active_payment = active_payment
        self.payment = payment
        self.created_payment = None
        self.updated_provider_data = False
        self.updated_status = None
        self.updated_refund_status = None

    async def get_active_by_order_id(self, *, session, order_id: int):
        return self.active_payment

    async def get_by_order_id(self, *, session, order_id: int):
        return self.payment if self.payment and self.payment.order_id == order_id else None

    async def get_by_id(self, *, session, payment_id: int):
        return self.payment if self.payment is not None and self.payment.id == payment_id else None

    async def get_by_provider_payment_id(self, *, session, provider_payment_id: str):
        return self.payment if self.payment is not None and self.payment.provider_payment_id == provider_payment_id else None

    async def create(self, *, session, order_id: int, amount, currency: str, status: str, provider: str, payment_url):
        self.created_payment = SimpleNamespace(
            id=501,
            order_id=order_id,
            amount=amount,
            currency=currency,
            status=status,
            provider=provider,
            provider_payment_id=None,
            payment_url=payment_url,
            created_date=datetime(2026, 5, 12, 10, 0, 0),
        )
        return self.created_payment

    async def update_provider_data(self, *, session, payment, provider_payment_id: str, payment_url: str, status: str):
        payment.provider_payment_id = provider_payment_id
        payment.payment_url = payment_url
        payment.status = status
        self.updated_provider_data = True
        return payment

    async def update_status(self, *, session, payment, status: str, paid_at=None, cancelled_at=None):
        payment.status = status
        payment.paid_at = paid_at
        payment.cancelled_at = cancelled_at
        self.updated_status = status
        return payment

    async def update_refund_status(self, *, session, payment, refund_status: str):
        payment.refund_status = refund_status
        self.updated_refund_status = refund_status
        return payment


class FakeProviderService(PaymentProviderService):
    def __init__(
        self,
        *,
        fail: bool = False,
        status: str = "pending",
        confirm_supported: bool = True,
        cancel_fail: bool = False,
        refund_fail: bool = False,
    ) -> None:
        self.fail = fail
        self.status = status
        self.confirm_supported = confirm_supported
        self.cancel_fail = cancel_fail
        self.refund_fail = refund_fail
        self.calls = []

    async def create_payment(self, **kwargs):
        self.calls.append(kwargs)
        if self.fail:
            raise PaymentProviderCreateError
        return ProviderPayment(
            provider_payment_id="provider-123",
            payment_url="https://payment.example.com/pay/123",
            status="pending",
        )

    async def get_payment_status(self, *, provider_payment_id: str, session=None):
        self.calls.append({"provider_payment_id": provider_payment_id})
        return ProviderPaymentStatus(
            status=self.status,
            paid_at=datetime(2026, 5, 12, 10, 5, 0) if self.status == "paid" else None,
        )

    async def confirm_payment(self, *, provider_payment_id: str, amount=None, session=None, currency=None):
        self.calls.append({"provider_payment_id": provider_payment_id, "amount": amount})
        if not self.confirm_supported:
            raise PaymentConfirmationNotSupportedError
        return ProviderPaymentStatus(
            status=self.status,
            paid_at=datetime(2026, 5, 12, 10, 10, 0) if self.status in {"paid", "succeeded"} else None,
        )

    async def cancel_payment(self, *, provider_payment_id: str, reason=None, session=None):
        self.calls.append({"provider_payment_id": provider_payment_id, "reason": reason})
        if self.cancel_fail:
            raise PaymentProviderCancelError
        return ProviderPaymentStatus(status="cancelled")

    async def refund_payment(self, *, provider_payment_id: str, amount, reason=None, session=None, currency=None, operation_key=None):
        if self.refund_fail:
            from source.errors.auth import PaymentProviderRefundError

            raise PaymentProviderRefundError
        return SimpleNamespace(provider_refund_id="refund-1", status="succeeded")


class FakeOrderCacheService:
    def __init__(self) -> None:
        self.invalidated = []

    async def invalidate_order(self, *, redis_service, user_id: int, order_id: int) -> None:
        self.invalidated.append((user_id, order_id))


class FakePaymentCacheService:
    def __init__(self) -> None:
        self.values = {}
        self.ttls = {}
        self.invalidated = []

    async def get_detail(self, *, redis_service, user_id: int, payment_id: int):
        return self.values.get((user_id, payment_id))

    async def set_detail(self, *, redis_service, user_id: int, payment_id: int, response, ttl_seconds: int):
        self.values[(user_id, payment_id)] = response
        self.ttls[(user_id, payment_id)] = ttl_seconds

    async def invalidate_detail(self, *, redis_service, user_id: int, payment_id: int):
        self.values.pop((user_id, payment_id), None)

    async def invalidate_payment(self, *, redis_service, user_id: int, payment_id: int):
        self.invalidated.append((user_id, payment_id))


class FakePaymentWebhookLogRepository:
    def __init__(self) -> None:
        self.logs = []

    async def exists_by_event_id(self, *, session, provider_event_id: str):
        return any(log.provider_event_id == provider_event_id for log in self.logs)

    async def create(self, **kwargs):
        log = SimpleNamespace(**kwargs)
        self.logs.append(log)
        return log


class FakeProfileCacheService:
    def __init__(self) -> None:
        self.deleted = []

    async def delete_summary(self, *, redis_service, user_id: int):
        self.deleted.append(user_id)


class FakeProductCacheService:
    def __init__(self) -> None:
        self.invalidated_popular = 0

    async def invalidate_popular(self, *, redis_service) -> None:
        self.invalidated_popular += 1


class FakeNotificationService:
    def __init__(self) -> None:
        self.payment_success = []
        self.refunds = []

    async def notify_payment_success(self, **kwargs):
        self.payment_success.append(kwargs["order"].id)

    async def notify_refund_created(self, **kwargs):
        self.refunds.append(kwargs["order"].id)


class FakeOneCIntegrationService:
    def __init__(self) -> None:
        self.marked = []

    async def mark_order_pending_sync(self, *, order):
        self.marked.append(order.id)


class DummyEmailService:
    pass


class DummyTelegramService:
    pass


def build_order(
    *,
    user_id: int = 1,
    payment_method: str = "online",
    payment_status: str = "unpaid",
    status: str = "pending_payment",
):
    return SimpleNamespace(
        id=101,
        user_id=user_id,
        order_number="ORD-000101",
        final_price=Decimal("2650.00"),
        status=status,
        payment_method=payment_method,
        payment_status=payment_status,
        customer_email="ivan@example.com",
    )


def build_payment(*, status: str = "pending"):
    return SimpleNamespace(
        id=500,
        order_id=101,
        amount=Decimal("2650.00"),
        currency="RUB",
        status=status,
        provider="yookassa",
        provider_payment_id="provider-123",
        payment_url="https://payment.example.com/pay/existing",
        paid_at=None,
        cancelled_at=None,
        created_date=datetime(2026, 5, 12, 9, 0, 0),
        updated_date=datetime(2026, 5, 12, 9, 5, 0),
        provider_secret="secret",
        raw_webhook_payload={"secret": True},
        refund_status=None,
    )


async def execute_create_payment(*, order=None, active_payment=None, provider_fail=False, settings_repository=None):
    order = build_order() if order is None else order
    payment_repository = FakePaymentRepository(active_payment=active_payment)
    order_repository = FakeOrderRepository(order)
    provider_service = FakeProviderService(fail=provider_fail)
    order_cache_service = FakeOrderCacheService()
    commiter = FakeCommiter()
    response = await PaymentService().create_payment(
        settings_repository=settings_repository,
        session=AsyncMock(),
        commiter=commiter,
        redis_service=None,
        user=SimpleNamespace(id=1, is_active=True, is_deleted=False),
        order=order,
        order_repository=order_repository,
        payment_repository=payment_repository,
        order_service=OrderService(),
        payment_provider_service=provider_service,
        order_cache_service=order_cache_service,
    )
    return SimpleNamespace(
        response=response,
        payment_repository=payment_repository,
        order_repository=order_repository,
        provider_service=provider_service,
        order_cache_service=order_cache_service,
        commiter=commiter,
    )


async def execute_get_payment_detail(*, order=None, payment="default", provider_status="pending", history_repository=None, commiter=None, **notification_dependencies):
    order = build_order() if order is None else order
    payment = build_payment() if payment == "default" else payment
    payment_repository = FakePaymentRepository(payment=payment)
    order_repository = FakeOrderRepository(order)
    provider_service = FakeProviderService(status=provider_status)
    payment_cache_service = FakePaymentCacheService()
    order_cache_service = FakeOrderCacheService()
    commiter = FakeCommiter() if commiter is None else commiter
    history_repository = AsyncMock() if history_repository is None else history_repository
    response = await PaymentService().get_payment_detail(
        **notification_dependencies,
        session=AsyncMock(),
        order_status_history_repository=history_repository,
        commiter=commiter,
        redis_service=None,
        user=SimpleNamespace(id=1, is_active=True, is_deleted=False),
        payment_id=500,
        payment_repository=payment_repository,
        order_repository=order_repository,
        payment_provider_service=provider_service,
        payment_cache_service=payment_cache_service,
        order_cache_service=order_cache_service,
    )
    return SimpleNamespace(
        history_repository=history_repository,
        response=response,
        payment_repository=payment_repository,
        order_repository=order_repository,
        provider_service=provider_service,
        payment_cache_service=payment_cache_service,
        order_cache_service=order_cache_service,
        commiter=commiter,
    )


async def execute_confirm_payment(*, order=None, payment=None, provider_status="paid", confirm_supported=True, amount=None, history_repository=None, commiter=None, **notification_dependencies):
    order = build_order(payment_status="waiting_for_capture") if order is None else order
    payment = build_payment(status="waiting_for_capture") if payment is None else payment
    payment_repository = FakePaymentRepository(payment=payment)
    order_repository = FakeOrderRepository(order)
    provider_service = FakeProviderService(status=provider_status, confirm_supported=confirm_supported)
    payment_cache_service = FakePaymentCacheService()
    order_cache_service = FakeOrderCacheService()
    commiter = FakeCommiter() if commiter is None else commiter
    history_repository = AsyncMock() if history_repository is None else history_repository
    response = await PaymentService().confirm_payment(
        **notification_dependencies,
        order_status_history_repository=history_repository,
        session=AsyncMock(),
        commiter=commiter,
        redis_service=None,
        user=SimpleNamespace(id=1, is_active=True, is_deleted=False),
        payment_id=500,
        amount=amount,
        payment_repository=payment_repository,
        order_repository=order_repository,
        payment_provider_service=provider_service,
        payment_cache_service=payment_cache_service,
        order_cache_service=order_cache_service,
    )
    return SimpleNamespace(
        history_repository=history_repository,
        response=response,
        payment_repository=payment_repository,
        order_repository=order_repository,
        provider_service=provider_service,
        payment_cache_service=payment_cache_service,
        order_cache_service=order_cache_service,
        commiter=commiter,
    )


async def execute_cancel_payment(
    *, order=None, payment="default", cancel_fail=False, role=None, payment_cache_service=None, assigned_store=None,
    **notification_dependencies,
):
    order = build_order() if order is None else order
    payment = build_payment(status="pending") if payment == "default" else payment
    payment_repository = FakePaymentRepository(payment=payment)
    order_repository = FakeOrderRepository(order)
    provider_service = FakeProviderService(cancel_fail=cancel_fail)
    payment_cache_service = payment_cache_service or FakePaymentCacheService()
    order_cache_service = FakeOrderCacheService()
    commiter = FakeCommiter()
    response = await PaymentService().cancel_payment(
        **notification_dependencies,
        session=AsyncMock(),
        commiter=commiter,
        redis_service=None,
        user=SimpleNamespace(id=1, is_active=True, is_deleted=False, role=role, assigned_pickup_point_id=assigned_store),
        payment_id=500,
        reason="Передумал оплачивать онлайн",
        payment_repository=payment_repository,
        order_repository=order_repository,
        payment_provider_service=provider_service,
        payment_cache_service=payment_cache_service,
        order_cache_service=order_cache_service,
    )
    return SimpleNamespace(
        response=response,
        payment_repository=payment_repository,
        order_repository=order_repository,
        provider_service=provider_service,
        payment_cache_service=payment_cache_service,
        order_cache_service=order_cache_service,
        commiter=commiter,
    )


class FakeRefundRepository:
    def __init__(self, refunded=Decimal("0")) -> None:
        self.refunded = refunded
        self.created = None

    async def sum_refunded_by_payment_id(self, *, session, payment_id: int):
        return self.refunded

    async def sum_succeeded_by_payment_id(self, *, session, payment_id: int):
        return self.refunded + (self.created.amount if self.created and self.created.status == "succeeded" else Decimal("0"))

    async def create(self, *, session, payment_id: int, amount, currency: str, status: str, reason: str | None, provider_refund_id: str | None):
        self.created = SimpleNamespace(
            id=301,
            payment_id=payment_id,
            amount=amount,
            currency=currency,
            status=status,
            reason=reason,
            provider_refund_id=provider_refund_id,
            created_date=datetime(2026, 5, 12, 10, 30, 0),
        )
        return self.created


async def execute_refund_payment(
    *, amount=None, refunded=Decimal("0"), payment=None, refund_fail=False, expected_available=None, assigned_store=None,
):
    payment = build_payment(status="paid") if payment is None else payment
    refund_repository = FakeRefundRepository(refunded=refunded)
    payment_repository = FakePaymentRepository(payment=payment)
    order_repository = FakeOrderRepository(build_order(payment_status="paid"))
    notification_service = FakeNotificationService()
    response = await PaymentService().refund_payment(
        session=AsyncMock(),
        commiter=FakeCommiter(),
        redis_service=None,
        user=SimpleNamespace(id=7, role=UserRole.ADMIN, assigned_pickup_point_id=assigned_store),
        payment_id=500,
        amount=amount,
        expected_available=expected_available,
        reason="Отмена заказа клиентом",
        payment_repository=payment_repository,
        refund_repository=refund_repository,
        order_repository=order_repository,
        payment_provider_service=FakeProviderService(refund_fail=refund_fail),
        payment_cache_service=FakePaymentCacheService(),
        order_cache_service=FakeOrderCacheService(),
        notification_service=notification_service,
        email_service=DummyEmailService(),
        telegram_service=DummyTelegramService(),
    )
    return SimpleNamespace(
        response=response,
        refund_repository=refund_repository,
        payment_repository=payment_repository,
        order_repository=order_repository,
        notification_service=notification_service,
    )


def build_webhook_body(*, event="payment.succeeded", event_id="evt-1", provider_payment_id="provider-123"):
    return json.dumps(
        {
            "id": event_id,
            "event": event,
            "object": {
                "id": provider_payment_id,
                "status": "canceled" if event == "payment.canceled" else "succeeded",
                "amount": {"value": "2650.00", "currency": "RUB"},
                "metadata": {"payment_id": "500"},
            },
        },
    ).encode("utf-8")


async def execute_webhook(
    *, body=None, payment="default", order=None, log_repository=None, history_repository=None, commiter=None,
    session=None, notices=None, web_push=None,
):
    body = build_webhook_body() if body is None else body
    payment = build_payment() if payment == "default" else payment
    order = build_order() if order is None else order
    payment_repository = FakePaymentRepository(payment=payment)
    order_repository = FakeOrderRepository(order)
    log_repository = FakePaymentWebhookLogRepository() if log_repository is None else log_repository
    payment_cache_service = FakePaymentCacheService()
    order_cache_service = FakeOrderCacheService()
    profile_cache_service = FakeProfileCacheService()
    product_cache_service = FakeProductCacheService()
    notification_service = FakeNotificationService()
    one_c_service = FakeOneCIntegrationService()
    commiter = FakeCommiter() if commiter is None else commiter
    history_repository = AsyncMock() if history_repository is None else history_repository
    signature = hmac.new(b"secret", body, hashlib.sha256).hexdigest()
    provider = PaymentProviderService()
    provider.request_yookassa = AsyncMock(return_value=json.loads(body)["object"])
    response = await PaymentWebhookService().process_webhook(
        order_status_history_repository=history_repository,
        raw_body=body,
        signature=signature,
        session=session or AsyncMock(),
        commiter=commiter,
        redis_service=AsyncMock() if notices else None,
        notification_repository=notices,
        web_push_service=web_push,
        push_subscription_repository=AsyncMock() if web_push else None,
        payment_provider_service=provider,
        payment_repository=payment_repository,
        payment_webhook_log_repository=log_repository,
        order_repository=order_repository,
        payment_cache_service=payment_cache_service,
        order_cache_service=order_cache_service,
        profile_cache_service=profile_cache_service,
        product_cache_service=product_cache_service,
        notification_service=notification_service,
        email_service=DummyEmailService(),
        telegram_service=DummyTelegramService(),
        one_c_integration_service=one_c_service,
    )
    return SimpleNamespace(
        history_repository=history_repository,
        response=response,
        payment_repository=payment_repository,
        order_repository=order_repository,
        log_repository=log_repository,
        payment_cache_service=payment_cache_service,
        order_cache_service=order_cache_service,
        profile_cache_service=profile_cache_service,
        product_cache_service=product_cache_service,
        notification_service=notification_service,
        one_c_service=one_c_service,
        commiter=commiter,
    )


@pytest.mark.asyncio
async def test_create_payment_success():
    result = await execute_create_payment()

    assert result.response.id == 501
    assert result.response.payment_url == "https://payment.example.com/pay/123"
    assert result.response.status == "pending"
    assert result.order_repository.updated_payment_status == "pending"
    assert result.payment_repository.updated_provider_data is True
    assert result.commiter.committed is True


@pytest.mark.asyncio
async def test_unpaid_placeholder_follows_selected_provider():
    payment = build_payment(status="unpaid")
    payment.payment_url = payment.provider_payment_id = None
    config = SimpleNamespace(payment_provider="robokassa", robokassa_is_test=True)
    repository = SimpleNamespace(get_or_create_default=AsyncMock(return_value=(config, False)))
    result = await execute_create_payment(active_payment=payment, settings_repository=repository)
    assert result.provider_service.calls[0]["robokassa_is_test"] is True
    assert result.provider_service.calls[0]["provider"] == payment.provider == "robokassa"


@pytest.mark.asyncio
async def test_create_payment_reuses_reservation_without_redirect():
    payment = build_payment(status="waiting_for_capture")
    payment.payment_url = None

    result = await execute_create_payment(active_payment=payment)

    assert result.response.id == payment.id
    assert result.response.status == "waiting_for_capture"
    assert result.response.payment_url is None
    assert result.provider_service.calls == []


@pytest.mark.asyncio
async def test_create_payment_returns_existing_active_payment():
    result = await execute_create_payment(active_payment=build_payment())

    assert result.response.id == 500
    assert result.response.payment_url == "https://payment.example.com/pay/existing"
    assert result.payment_repository.created_payment is None
    assert result.provider_service.calls == []


@pytest.mark.asyncio
async def test_create_payment_rejects_foreign_order():
    with pytest.raises(OrderAccessDeniedError):
        await execute_create_payment(order=build_order(user_id=2))


@pytest.mark.asyncio
async def test_create_payment_rejects_paid_order():
    with pytest.raises(OrderAlreadyPaidError):
        await execute_create_payment(order=build_order(payment_status="paid"))


@pytest.mark.asyncio
async def test_create_payment_rejects_on_delivery_order():
    with pytest.raises(OrderPaymentMethodNotOnlineError):
        await execute_create_payment(order=build_order(payment_method="on_delivery"))


@pytest.mark.asyncio
async def test_create_payment_reports_order_not_found():
    repository = FakeOrderRepository(None)
    order = await repository.get_by_id(session=None, order_id=101)

    assert order is None


@pytest.mark.asyncio
async def test_create_payment_rolls_back_on_provider_error():
    with pytest.raises(PaymentProviderCreateError):
        await execute_create_payment(provider_fail=True)


@pytest.mark.asyncio
async def test_create_payment_invalidates_order_cache():
    result = await execute_create_payment()

    assert result.order_cache_service.invalidated == [(1, 101)]


@pytest.mark.asyncio
async def test_get_payment_detail_success(monkeypatch):
    monkeypatch.setattr("source.services.payment.settings.payments.status_sync_enabled", False)

    result = await execute_get_payment_detail()

    assert result.response.id == 500
    assert result.response.order_number == "ORD-000101"
    assert result.payment_cache_service.ttls[(1, 500)] == 30


@pytest.mark.asyncio
async def test_get_payment_detail_rejects_foreign_payment(monkeypatch):
    monkeypatch.setattr("source.services.payment.settings.payments.status_sync_enabled", False)

    with pytest.raises(PaymentAccessDeniedError):
        await execute_get_payment_detail(order=build_order(user_id=2))


@pytest.mark.asyncio
async def test_get_payment_detail_reports_missing_payment(monkeypatch):
    monkeypatch.setattr("source.services.payment.settings.payments.status_sync_enabled", False)

    with pytest.raises(PaymentNotFoundError):
        await execute_get_payment_detail(payment=None)


@pytest.mark.asyncio
async def test_get_payment_detail_updates_status_from_provider(monkeypatch):
    monkeypatch.setattr("source.services.payment.settings.payments.status_sync_enabled", True)

    result = await execute_get_payment_detail(provider_status="paid")

    assert result.response.status == "paid"
    assert result.response.paid_at == datetime(2026, 5, 12, 10, 5, 0)
    assert result.payment_repository.updated_status == "paid"
    assert result.order_repository.updated_payment_status == "paid"
    assert result.order_cache_service.invalidated == [(1, 101)]
    assert result.order_repository.updated_status == "new"
    assert result.commiter.committed is True


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["cancelled", "failed"])
async def test_payment_history_keeps_new_reservation_unchanged(monkeypatch, status):
    monkeypatch.setattr("source.services.payment.settings.payments.status_sync_enabled", True)

    result = await execute_get_payment_detail(
        order=build_order(payment_status="waiting_for_capture"),
        payment=build_payment(status=status),
        provider_status="pending",
    )

    assert result.response.status == status
    assert result.response.payment_url is None
    assert result.order_repository.updated_payment_status is None
    assert result.payment_repository.updated_status is None


@pytest.mark.asyncio
async def test_get_payment_detail_does_not_return_secret_fields(monkeypatch):
    monkeypatch.setattr("source.services.payment.settings.payments.status_sync_enabled", False)

    result = await execute_get_payment_detail()
    payload = result.response.model_dump()

    assert "provider_secret" not in payload
    assert "raw_webhook_payload" not in payload


@pytest.mark.asyncio
async def test_confirm_payment_success(monkeypatch):
    monkeypatch.setattr("source.services.payment.settings.payments.capture_mode", "manual")

    result = await execute_confirm_payment(provider_status="succeeded")

    assert result.response.status == "paid"
    assert result.response.paid_at == datetime(2026, 5, 12, 10, 10, 0)
    assert result.order_repository.updated_payment_status == "paid"
    assert result.order_repository.updated_status == "new"
    assert result.commiter.committed is True


@pytest.mark.asyncio
@pytest.mark.parametrize("changes", [
    {"status": "cancelled"}, {"status": "completed"}, {"payment_method": "on_delivery"},
    {"payment_status": "paid"}, {"payment_status": "refunded"}, {"payment_status": "pending"},
])
async def test_confirmation_requires_an_order_waiting_for_this_payment(monkeypatch, changes):
    monkeypatch.setattr(settings.payments, "capture_mode", "manual")
    order = build_order(**{"payment_status": "waiting_for_capture", **changes})
    with pytest.raises(PaymentConfirmationStatusNotAllowedError):
        await execute_confirm_payment(order=order)


@pytest.mark.asyncio
async def test_cannot_confirm_an_older_hold_or_changed_amount(monkeypatch):
    monkeypatch.setattr(settings.payments, "capture_mode", "manual")
    payment = build_payment(status="waiting_for_capture")
    payment.amount += Decimal("0.01")
    with pytest.raises(PaymentConfirmationAmountMismatchError):
        await execute_confirm_payment(payment=payment)
    newer = build_payment(status="pending")
    newer.id += 1
    monkeypatch.setattr(FakePaymentRepository, "get_by_order_id", AsyncMock(return_value=newer))
    with pytest.raises(PaymentConfirmationStatusNotAllowedError):
        await execute_confirm_payment()


@pytest.mark.asyncio
@pytest.mark.parametrize("mode, provider", [("automatic", "yookassa"), ("manual", "robokassa")])
async def test_confirmation_not_available_for_other_payment_flows(monkeypatch, mode, provider):
    monkeypatch.setattr(settings.payments, "capture_mode", mode)
    payment = build_payment(status="waiting_for_capture")
    payment.provider = provider
    with pytest.raises(PaymentConfirmationNotSupportedError):
        await execute_confirm_payment(payment=payment)


@pytest.mark.asyncio
async def test_confirm_payment_rejects_foreign_payment(monkeypatch):
    monkeypatch.setattr("source.services.payment.settings.payments.capture_mode", "manual")

    with pytest.raises(PaymentAccessDeniedError):
        await execute_confirm_payment(order=build_order(user_id=2))


@pytest.mark.asyncio
async def test_confirm_payment_rejects_paid_payment(monkeypatch):
    monkeypatch.setattr("source.services.payment.settings.payments.capture_mode", "manual")

    with pytest.raises(PaymentAlreadyConfirmedError):
        await execute_confirm_payment(payment=build_payment(status="paid"))


@pytest.mark.asyncio
async def test_confirm_payment_rejects_unsupported_provider(monkeypatch):
    monkeypatch.setattr("source.services.payment.settings.payments.capture_mode", "manual")

    with pytest.raises(PaymentConfirmationNotSupportedError):
        await execute_confirm_payment(confirm_supported=False)


@pytest.mark.asyncio
async def test_confirm_payment_marks_order_paid(monkeypatch):
    monkeypatch.setattr("source.services.payment.settings.payments.capture_mode", "manual")

    result = await execute_confirm_payment()

    assert result.order_repository.updated_payment_status == "paid"


@pytest.mark.asyncio
async def test_webhook_processes_payment_succeeded(monkeypatch):
    monkeypatch.setattr("source.services.payment.settings.payments.provider_webhook_secret", "secret")
    monkeypatch.setattr("source.services.payment.settings.payments.webhook_verify_signature", True)

    result = await execute_webhook()

    assert result.response.message == "Webhook processed"
    assert result.payment_repository.updated_status == "paid"
    assert result.order_repository.updated_payment_status == "paid"
    assert result.order_repository.updated_status == "new"
    assert result.notification_service.payment_success == [101]
    assert result.one_c_service.marked == [101]
    assert result.product_cache_service.invalidated_popular == 1


@pytest.mark.asyncio
async def test_webhook_processes_payment_canceled(monkeypatch):
    monkeypatch.setattr("source.services.payment.settings.payments.provider_webhook_secret", "secret")
    monkeypatch.setattr("source.services.payment.settings.payments.webhook_verify_signature", True)

    result = await execute_webhook(body=build_webhook_body(event="payment.canceled", event_id="evt-2"))

    assert result.payment_repository.updated_status == "cancelled"
    assert result.order_repository.updated_payment_status == "unpaid"
    assert result.product_cache_service.invalidated_popular == 0


@pytest.mark.asyncio
async def test_webhook_rejects_invalid_signature(monkeypatch):
    monkeypatch.setattr("source.services.payment.settings.payments.provider_webhook_secret", "secret")
    monkeypatch.setattr("source.services.payment.settings.payments.webhook_verify_signature", True)

    with pytest.raises(InvalidPaymentWebhookSignatureError):
        await PaymentWebhookService().process_webhook(
            order_status_history_repository=AsyncMock(),
            raw_body=b"OutSum=2650.00&InvId=500&SignatureValue=bad&Shp_order_number=ORD-000101&Shp_payment_id=500",
            signature="bad",
            session=None,
            commiter=FakeCommiter(),
            redis_service=None,
            payment_provider_service=PaymentProviderService(),
            payment_repository=FakePaymentRepository(payment=build_payment()),
            payment_webhook_log_repository=FakePaymentWebhookLogRepository(),
            order_repository=FakeOrderRepository(build_order()),
            payment_cache_service=FakePaymentCacheService(),
            order_cache_service=FakeOrderCacheService(),
            profile_cache_service=FakeProfileCacheService(),
            notification_service=FakeNotificationService(),
            email_service=DummyEmailService(),
            telegram_service=DummyTelegramService(),
            one_c_integration_service=FakeOneCIntegrationService(),
        )


@pytest.mark.asyncio
async def test_webhook_is_idempotent(monkeypatch):
    monkeypatch.setattr("source.services.payment.settings.payments.provider_webhook_secret", "secret")
    monkeypatch.setattr("source.services.payment.settings.payments.webhook_verify_signature", True)
    logs = FakePaymentWebhookLogRepository()

    first = await execute_webhook(log_repository=logs)
    second = await execute_webhook(log_repository=logs)

    assert first.payment_repository.updated_status == "paid"
    assert second.payment_repository.updated_status is None
    assert len(logs.logs) == 1


@pytest.mark.asyncio
async def test_webhook_retries_until_payment_is_committed(monkeypatch):
    monkeypatch.setattr("source.services.payment.settings.payments.provider_webhook_secret", "secret")
    monkeypatch.setattr("source.services.payment.settings.payments.webhook_verify_signature", True)

    with pytest.raises(RuntimeError, match="retry webhook"):
        await execute_webhook(payment=None)


@pytest.mark.asyncio
async def test_webhook_invalidates_redis_cache(monkeypatch):
    monkeypatch.setattr("source.services.payment.settings.payments.provider_webhook_secret", "secret")
    monkeypatch.setattr("source.services.payment.settings.payments.webhook_verify_signature", True)

    result = await execute_webhook()

    assert result.payment_cache_service.invalidated == [(1, 500)]
    assert result.order_cache_service.invalidated == [(1, 101)]
    assert result.profile_cache_service.deleted == [1]


@pytest.mark.asyncio
@pytest.mark.parametrize("enabled", [False, True])
async def test_admin_cancellation_sends_the_status_only_to_the_buyer(monkeypatch, enabled):
    config = SimpleNamespace(notify_customer_payment=enabled)
    monkeypatch.setattr("source.repositories.notification.NotificationSettingsRepository.get", AsyncMock(return_value=config))
    notices = AsyncMock()
    notices.create.return_value = SimpleNamespace(id=183)
    push = AsyncMock()
    await execute_cancel_payment(
        role=UserRole.ADMIN, order=build_order(user_id=7), notification_repository=notices,
        web_push_service=push, push_subscription_repository=AsyncMock(),
    )
    if not enabled:
        notices.create.assert_not_awaited()
        push.send_to_user.assert_not_awaited()
        return
    notices.create.assert_awaited_once()
    push.send_to_user.assert_awaited_once()
    assert notices.create.await_args.kwargs["user_id"] == 7
    data = push.send_to_user.await_args.kwargs
    assert data["user_id"] == 7 and data["url"] == "/profile/orders/101?notice=183"
    assert "отменён" in data["title"]


@pytest.mark.asyncio
async def test_cancel_payment_success():
    result = await execute_cancel_payment()

    assert result.response.message == "Платёж отменён"
    assert result.response.payment.status == "cancelled"
    assert result.response.payment.cancelled_at is not None
    assert result.order_repository.updated_payment_status == "unpaid"
    assert result.payment_cache_service.values == {}
    assert result.order_cache_service.invalidated == [(1, 101)]
    assert result.commiter.committed is True


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["newer", "paid", "collected", "unknown", "robokassa", "wrong_method"])
async def test_cancel_only_current_open_payment(monkeypatch, case):
    order = build_order(payment_status="pending")
    payment = build_payment()
    if case == "newer":
        newer = build_payment()
        newer.id += 1
        monkeypatch.setattr(FakePaymentRepository, "get_by_order_id", AsyncMock(return_value=newer))
    elif case == "paid":
        order.payment_status = "paid"
    elif case == "collected":
        order.status = "assembled"
    elif case == "wrong_method":
        order.payment_method = "on_delivery"
    else:
        payment.provider = case
    void = AsyncMock(return_value=ProviderPaymentStatus(status="cancelled"))
    monkeypatch.setattr(FakeProviderService, "cancel_payment", void)
    with pytest.raises(PaymentCancellationStatusNotAllowedError):
        await execute_cancel_payment(order=order, payment=payment)
    void.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["paid", "pending", "waiting_for_capture"])
async def test_cancel_requires_bank_confirmation(monkeypatch, status):
    payment = build_payment(status="waiting_for_capture")
    order = build_order(payment_status="authorized")
    monkeypatch.setattr(
        FakeProviderService, "cancel_payment", AsyncMock(return_value=ProviderPaymentStatus(status=status)),
    )
    with pytest.raises(PaymentProviderCancelError):
        await execute_cancel_payment(order=order, payment=payment)
    assert order.payment_status == "authorized"
    assert payment.status == "waiting_for_capture"
    assert payment.cancelled_at is None


@pytest.mark.asyncio
async def test_cancel_payment_rejects_paid_payment():
    with pytest.raises(PaymentAlreadyPaidError):
        await execute_cancel_payment(payment=build_payment(status="paid"))


@pytest.mark.asyncio
async def test_cancel_payment_rejects_foreign_payment():
    with pytest.raises(PaymentAccessDeniedError):
        await execute_cancel_payment(order=build_order(user_id=2))


@pytest.mark.asyncio
@pytest.mark.parametrize("role", [UserRole.ADMIN, UserRole.MANAGER])
async def test_admin_and_manager_can_cancel_customer_payment(role):
    cache = FakePaymentCacheService()
    cache.values[(2, 500)] = "Previously cached customer payment"
    result = await execute_cancel_payment(order=build_order(user_id=2), role=role, payment_cache_service=cache)
    assert result.response.payment.status == "cancelled"
    assert cache.values == {}
    assert result.order_cache_service.invalidated == [(2, 101)]


@pytest.mark.asyncio
@pytest.mark.parametrize("role", [UserRole.CUSTOMER, UserRole.COURIER, UserRole.PICKER, UserRole.CONTENT_MANAGER])
async def test_other_roles_cannot_cancel_foreign_payment(role):
    with pytest.raises(PaymentAccessDeniedError):
        await execute_cancel_payment(order=build_order(user_id=2), role=role)


@pytest.mark.asyncio
async def test_cancel_payment_reports_missing_payment():
    with pytest.raises(PaymentNotFoundError):
        await execute_cancel_payment(payment=None)


@pytest.mark.asyncio
async def test_cancel_payment_reports_provider_error():
    with pytest.raises(PaymentProviderCancelError):
        await execute_cancel_payment(cancel_fail=True)


@pytest.mark.asyncio
async def test_refund_payment_full_success():
    result = await execute_refund_payment()

    assert result.response.message == "Возврат создан"
    assert result.response.refund.amount == Decimal("2650.00")
    assert result.payment_repository.updated_refund_status == "refunded"
    assert result.order_repository.updated_payment_status == "refunded"
    assert result.refund_repository.created is not None


@pytest.mark.asyncio
async def test_refund_payment_partial_success():
    result = await execute_refund_payment(amount=Decimal("650.00"))

    assert result.response.refund.amount == Decimal("650.00")
    assert result.payment_repository.updated_refund_status == "partial_refunded"
    assert result.order_repository.updated_payment_status == "partial_refunded"


@pytest.mark.asyncio
async def test_customer_cannot_refund():
    with pytest.raises(Exception):
        await require_admin_or_manager(SimpleNamespace(role=UserRole.CUSTOMER))


@pytest.mark.asyncio
async def test_refund_payment_rejects_unpaid_payment():
    with pytest.raises(PaymentNotPaidError):
        await execute_refund_payment(payment=build_payment(status="pending"))


@pytest.mark.asyncio
async def test_refund_payment_rejects_amount_above_available():
    with pytest.raises(RefundAmountExceedsAvailableError):
        await execute_refund_payment(amount=Decimal("3000.00"))


@pytest.mark.asyncio
async def test_refund_payment_updates_order_status():
    result = await execute_refund_payment(amount=Decimal("100.00"))

    assert result.order_repository.updated_payment_status == "partial_refunded"


@pytest.mark.asyncio
async def test_pending_refund_does_not_turn_captured_order_into_unpaid(monkeypatch):
    async def pending(self, **kwargs):
        return SimpleNamespace(provider_refund_id="pending-refund", status="pending")
    monkeypatch.setattr(FakeProviderService, "refund_payment", pending)
    result = await execute_refund_payment(amount=Decimal("100.00"))
    assert result.payment_repository.updated_refund_status == "pending"
    assert result.order_repository.updated_payment_status is None
    assert result.refund_repository.created.status == "pending"


@pytest.mark.asyncio
async def test_refund_payment_saves_refund():
    result = await execute_refund_payment(amount=Decimal("100.00"))

    assert result.refund_repository.created.payment_id == 500


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["pending_payment", "new", "processing", "cancelled"])
async def test_successful_payment_history_only_records_actual_order_transition(monkeypatch, status):
    monkeypatch.setattr(settings.payments, "capture_mode", "manual")
    monkeypatch.setattr(settings.payments, "status_sync_enabled", True)
    for execute, actor in [(execute_confirm_payment, 1), (execute_webhook, None), (execute_get_payment_detail, None)]:
        kwargs = {"provider_status": "paid"} if execute is execute_get_payment_detail else {}
        order = build_order(status=status)
        if execute is execute_confirm_payment:
            order.payment_status = "waiting_for_capture"
            if status not in {"pending_payment", "new"}:
                history = AsyncMock()
                with pytest.raises(PaymentConfirmationStatusNotAllowedError):
                    await execute(order=order, history_repository=history)
                history.create.assert_not_awaited()
                assert order.status == status
                continue
        result = await execute(order=order, **kwargs)
        if status == "pending_payment":
            result.history_repository.create.assert_awaited_once()
            entry = result.history_repository.create.await_args.kwargs
            assert entry["order_id"] == result.order_repository.order.id
            assert entry["old_status"] == "pending_payment"
            assert entry["status"] == "new"
            assert entry["changed_by"] == actor
            assert entry["comment"] == "Оплата подтверждена платёжным провайдером"
        else:
            result.history_repository.create.assert_not_awaited()


@pytest.mark.asyncio
async def test_duplicate_successful_webhook_does_not_duplicate_order_history():
    payment = build_payment()
    order = build_order()
    logs = FakePaymentWebhookLogRepository()
    first = await execute_webhook(payment=payment, order=order, log_repository=logs)
    repeated = await execute_webhook(payment=payment, order=order, log_repository=logs)
    first.history_repository.create.assert_awaited_once()
    repeated.history_repository.create.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("execute", [execute_confirm_payment, execute_webhook, execute_get_payment_detail])
async def test_payment_transition_rolls_back_if_history_cannot_be_saved(monkeypatch, execute):
    monkeypatch.setattr(settings.payments, "capture_mode", "manual")
    monkeypatch.setattr(settings.payments, "status_sync_enabled", True)
    history = AsyncMock()
    history.create.side_effect = RuntimeError("History storage unavailable")
    commiter = FakeCommiter()
    with pytest.raises(RuntimeError, match="History storage unavailable"):
        kwargs = {"provider_status": "paid"} if execute is execute_get_payment_detail else {}
        await execute(history_repository=history, commiter=commiter, **kwargs)
    assert commiter.rolled_back
    assert not commiter.committed


@pytest.mark.asyncio
async def test_status_poll_before_webhook_keeps_one_order_transition(monkeypatch):
    monkeypatch.setattr(settings.payments, "status_sync_enabled", True)
    payment = build_payment()
    order = build_order()
    polled = await execute_get_payment_detail(payment=payment, order=order, provider_status="paid")
    callback = await execute_webhook(payment=payment, order=order)
    assert order.status == "new"
    polled.history_repository.create.assert_awaited_once()
    callback.history_repository.create.assert_not_awaited()


@pytest.mark.asyncio
async def test_poll_rechecks_locked_payment_to_preserve_concurrent_success(monkeypatch):
    monkeypatch.setattr(settings.payments, "status_sync_enabled", True)
    payment = build_payment()
    order = build_order(status="new", payment_status="paid")
    async def concurrent_success(self, **kwargs):
        payment.status = "paid"
        return ProviderPaymentStatus(status="cancelled")
    monkeypatch.setattr(FakeProviderService, "get_payment_status", concurrent_success)
    result = await execute_get_payment_detail(payment=payment, order=order)
    assert result.response.status == "paid"
    assert order.payment_status == "paid"
    result.history_repository.create.assert_not_awaited()
    assert result.payment_repository.updated_status is None


@pytest.mark.asyncio
async def test_paid_payment_detail_does_not_depend_on_provider_availability(monkeypatch):
    monkeypatch.setattr(settings.payments, "status_sync_enabled", True)
    provider = AsyncMock(side_effect=RuntimeError("Provider unavailable"))
    monkeypatch.setattr(FakeProviderService, "get_payment_status", provider)
    result = await execute_get_payment_detail(payment=build_payment(status="paid"), order=build_order(status="new", payment_status="paid"))
    assert result.response.status == "paid"
    provider.assert_not_awaited()
    result.history_repository.create.assert_not_awaited()
    assert result.payment_repository.updated_status is None


@pytest.mark.parametrize("signature", ["é", "подпись"])
def test_yookassa_signature_rejects_non_ascii_without_comparison_error(monkeypatch, signature):
    monkeypatch.setattr(settings.payments, "provider_webhook_secret", "test-only-secret")
    assert PaymentProviderService().verify_webhook_signature(raw_body=b"{}", signature=signature) is False


@pytest.mark.asyncio
@pytest.mark.parametrize("settlement", ["confirm", "detail"])
async def test_successful_settlement_survives_external_notification_failure(monkeypatch, settlement):
    monkeypatch.setattr("source.repositories.notification.NotificationSettingsRepository.get", AsyncMock(return_value=None))
    monkeypatch.setattr(settings.payments, "capture_mode", "manual")
    monkeypatch.setattr(settings.payments, "status_sync_enabled", True)
    commiter = FakeCommiter()
    notices = AsyncMock()

    async def fail_delivery(**kwargs):
        assert commiter.committed is True
        assert "notification_repository" not in kwargs
        notices.create.assert_awaited_once()
        raise RuntimeError("Synthetic notification outage")

    execute = execute_confirm_payment if settlement == "confirm" else execute_get_payment_detail
    result = await execute(provider_status="paid", commiter=commiter,
        notification_repository=notices,
        notification_service=SimpleNamespace(notify_payment_success=fail_delivery))

    assert result.response.status == "paid"
    assert result.order_repository.order.payment_status == "paid"
    assert result.order_repository.order.sync_status == "pending"
    assert commiter.committed is True
    assert commiter.rolled_back is True
    saved = notices.create.await_args.kwargs
    assert saved["type"] == "payment"
    assert result.order_repository.order.order_number in saved["message"]
    assert "Оплата получена" in saved["title"] and result.order_repository.order.order_number in saved["title"]


@pytest.mark.asyncio
async def test_another_operator_has_already_refunded_part_of_the_payment():
    with pytest.raises(RefundAmountExceedsAvailableError):
        await execute_refund_payment(
            amount=Decimal("100.00"), refunded=Decimal("200.00"), expected_available=Decimal("2650.00"),
        )
    result = await execute_refund_payment(
        amount=Decimal("100.00"), refunded=Decimal("200.00"), expected_available=Decimal("2450.00"),
    )
    assert result.response.refund.amount == Decimal("100.00")


@pytest.mark.asyncio
async def test_manager_can_only_manage_payments_for_their_assigned_store():
    order = build_order(user_id=3)
    order.fulfilling_store_id = 1
    with pytest.raises(PaymentAccessDeniedError):
        await execute_cancel_payment(order=order, role=UserRole.MANAGER, assigned_store=2)
    with pytest.raises(PaymentAccessDeniedError):
        await execute_refund_payment(assigned_store=2)
    result = await execute_cancel_payment(order=order, role=UserRole.MANAGER, assigned_store=1)
    assert result.response.payment.status == "cancelled"


@pytest.mark.asyncio
async def test_payment_cancellation_links_to_the_notice_and_order(monkeypatch):
    monkeypatch.setattr("source.repositories.notification.NotificationSettingsRepository.get", AsyncMock(return_value=None))
    notices = AsyncMock()
    notices.create.return_value = SimpleNamespace(id=27)
    push = AsyncMock()
    await execute_webhook(body=build_webhook_body(event="payment.canceled"), notices=notices, web_push=push)
    notice = notices.create.await_args.kwargs
    data = push.send_to_user.await_args.kwargs
    assert data["url"] == "/profile/orders/101?notice=27"
    assert data["body"] == notice["message"]
    assert data["title"] == "Платёж отменён · ORD-000101"
    assert "2650,00 ₽" in data["body"] and "оплатить снова" in data["body"]
    assert len(data["body"]) <= 70


@pytest.mark.asyncio
async def test_cancelled_order_notification_does_not_ask_to_pay_again(monkeypatch):
    monkeypatch.setattr("source.repositories.notification.NotificationSettingsRepository.get", AsyncMock(return_value=None))
    notices = AsyncMock()
    await execute_webhook(
        body=build_webhook_body(event="payment.canceled"),
        order=build_order(status="cancelled"),
        notices=notices,
    )
    message = notices.create.await_args.kwargs["message"]
    assert "2650,00 ₽" in message and "Заказ отменён" in message
    assert "оплатить" not in message


@pytest.mark.asyncio
@pytest.mark.parametrize("already_succeeded", [False, True])
async def test_provider_refund_notification_shows_the_amount_once(monkeypatch, already_succeeded):
    monkeypatch.setattr("source.services.payment_webhook.customer_notification_enabled", AsyncMock(return_value=True))
    notices = AsyncMock()
    notices.create.return_value = SimpleNamespace(id=28)
    push = AsyncMock()
    session = AsyncMock()
    refund = SimpleNamespace(
        payment_id=500, amount=Decimal("215.50"), status="succeeded" if already_succeeded else "pending",
    )
    session.scalar.side_effect = [refund, Decimal("315.50")]
    payment = build_payment(status="paid")
    payment.refund_status = "partial_refunded"
    body = json.dumps({"event": "refund.succeeded", "object": {
        "id": "refund-55", "payment_id": payment.provider_payment_id, "status": "succeeded",
        "amount": {"value": "215.50", "currency": "RUB"},
    }}).encode()
    await execute_webhook(body=body, session=session, payment=payment, order=build_order(payment_status="paid"),
                          notices=notices, web_push=push)
    if already_succeeded:
        notices.create.assert_not_awaited()
        push.send_to_user.assert_not_awaited()
        return
    assert refund.status == "succeeded"
    notice = notices.create.await_args.kwargs
    data = push.send_to_user.await_args.kwargs
    assert data["url"] == "/profile/orders/101?notice=28"
    assert data["body"] == notice["message"]
    assert "215,50 ₽" in data["body"] and "315,50 ₽" in data["body"]
    assert "ORD-000101" in data["title"]


@pytest.mark.asyncio
@pytest.mark.parametrize("settlement", ["confirm", "poll"])
async def test_settled_order_links_to_its_existing_payment_notice(monkeypatch, settlement):
    from source.services.notifications import NotificationService

    monkeypatch.setattr("source.repositories.notification.NotificationSettingsRepository.get", AsyncMock(return_value=None))
    monkeypatch.setattr(settings.payments, "capture_mode", "manual")
    monkeypatch.setattr(settings.payments, "status_sync_enabled", True)
    notices = AsyncMock()
    notices.create.return_value = SimpleNamespace(id=16)
    push = AsyncMock()
    order = build_order(payment_status="waiting_for_capture")
    order.customer_email = None
    execute = execute_confirm_payment if settlement == "confirm" else execute_get_payment_detail
    await execute(
        provider_status="paid", order=order, notification_repository=notices, notification_service=NotificationService(),
        web_push_service=push, push_subscription_repository=AsyncMock(), telegram_service=AsyncMock(),
    )
    notices.create.assert_awaited_once()
    push.send_to_user.assert_awaited_once()
    assert push.send_to_user.await_args.kwargs["url"] == "/profile/orders/101?notice=16"
