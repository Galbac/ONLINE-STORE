from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from source.services.notifications import NotificationService


@pytest.fixture(autouse=True)
def default_notification_policy(monkeypatch):
    monkeypatch.setattr("source.repositories.notification.NotificationSettingsRepository.get", AsyncMock(return_value=None))


def order(**changes):
    return SimpleNamespace(**({"id": 51, "user_id": 4, "order_number": "FACT-51", "final_price": Decimal("5000"),
        "customer_email": None, "status": "pending_payment", "payment_status": "unpaid", "delivery_type": "pickup"} | changes))


@pytest.mark.asyncio
@pytest.mark.parametrize("delivery_type", ["pickup", "delivery"])
@pytest.mark.parametrize("payment_status", ["unpaid", "waiting_for_capture", "paid"])
async def test_created_push_does_not_claim_assembly_or_courier_has_started(delivery_type, payment_status):
    push = AsyncMock()
    await NotificationService().notify_order_created(order=order(delivery_type=delivery_type, payment_status=payment_status),
        session=object(), email_service=AsyncMock(), telegram_service=AsyncMock(),
        web_push_service=push, push_subscription_repository=object())
    payload = push.send_to_user.await_args.kwargs
    assert payload["url"] == "/profile/orders/51"
    assert "начали сборку" not in payload["body"].lower()
    assert "курьер" not in payload["body"].lower()


@pytest.mark.asyncio
async def test_delivering_push_does_not_invent_arrival_time():
    push = AsyncMock()
    await NotificationService().notify_order_status_changed(order=order(status="delivering", delivery_type="delivery"),
        session=object(), notification_repository=AsyncMock(), email_service=AsyncMock(), telegram_service=AsyncMock(),
        web_push_service=push, push_subscription_repository=object())
    payload = push.send_to_user.await_args.kwargs
    assert "FACT-51" in payload["body"]
    assert "20-30" not in payload["body"]
    assert "мин" not in payload["body"]


@pytest.mark.asyncio
async def test_payment_push_does_not_claim_an_unverified_receipt_exists():
    push = AsyncMock()
    await NotificationService().notify_payment_success(order=order(payment_status="paid"), session=object(),
        email_service=AsyncMock(), telegram_service=AsyncMock(), web_push_service=push, push_subscription_repository=object())
    payload = push.send_to_user.await_args.kwargs
    assert "FACT-51" in payload["body"]
    assert "чек сформирован" not in payload["body"].lower()


@pytest.mark.asyncio
async def test_cancelled_push_does_not_promise_an_automatic_refund():
    push = AsyncMock()
    await NotificationService().notify_order_cancelled(order=order(status="cancelled", payment_status="paid"), session=object(),
        email_service=AsyncMock(), telegram_service=AsyncMock(), web_push_service=push, push_subscription_repository=object())
    assert "вернутся" not in push.send_to_user.await_args.kwargs["body"].lower()
