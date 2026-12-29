from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from source.services.notifications import NotificationService, order_notice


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
async def test_web_push_links_order_and_exact_inbox_message():
    push = AsyncMock()
    repo = AsyncMock()
    repo.create.return_value = SimpleNamespace(id=418)
    await NotificationService().notify_order_cancelled(
        order=order(status="cancelled", cancel_reason="Личный текст клиента"),
        session=object(), email_service=AsyncMock(), telegram_service=AsyncMock(),
        notification_repository=repo, web_push_service=push, push_subscription_repository=object(),
    )
    payload = push.send_to_user.await_args.kwargs
    assert payload["url"] == "/profile/orders/51?notice=418"
    assert "Личный текст клиента" not in payload["body"]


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

@pytest.mark.parametrize("delivery_type", ["pickup", "delivery"])
@pytest.mark.parametrize("status", ["created", "confirmed", "assembling", "assembled", "ready_for_pickup",
                                     "delivering", "delivered", "cancelled", "paid", "refund"])
def test_push_identifies_order_and_keeps_personal_data_private(delivery_type, status):
    title, body = order_notice(order(delivery_type=delivery_type, cancel_reason="Секретная причина"), status)
    assert "FACT-51" in title + body and "Секретная причина" not in title + body
    assert len(title) <= 80 and len(body) <= 200
    assert "Новый статус" not in body


def test_pickup_has_distinct_assembly_and_release_messages():
    assembled = order_notice(order(), "assembled")
    ready = order_notice(order(), "ready_for_pickup")
    assert "готов к выдаче" not in assembled[0] and "Сообщим" in assembled[1]
    assert "готов к выдаче" in ready[0] and "Заберите" in ready[1]


def test_pending_card_authorization_never_asks_to_pay_again():
    data = order(payment_method="online", payment_status="waiting_for_capture")
    assert "оплатить" not in order_notice(data, "created")[1]
    assert "оплатить" in order_notice(order(payment_method="online"), "created")[1]
