from datetime import date, time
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
    assert "Оплачивать заказ не нужно" in payload["body"]
    assert "Личный текст клиента" in repo.create.await_args.kwargs["message"]
    assert repo.create.await_args.kwargs["push_body"] == payload["body"]


@pytest.mark.parametrize(("status", "expected"), [
    ("unpaid", "Оплачивать заказ не нужно"),
    ("failed", "Оплачивать заказ не нужно"),
    ("paid", "Статус возврата"),
    ("refunded", "Возврат оформлен полностью"),
    ("partial_refunded", "Частичный возврат"),
    ("waiting_for_capture", "резерв"),
])
def test_cancelled_order_describes_payment_without_disclosing_reason(status, expected):
    title, body = order_notice(order(payment_status=status, cancelled_by="admin", cancel_reason="Телефон 123"), "cancelled")
    assert "FACT-51" in title and expected in body
    assert "5000 ₽" in body and "Самовывоз" in body and "Телефон" not in body
    assert "магазин" in (title + body).lower()
    assert len(body) <= 200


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


@pytest.mark.asyncio
@pytest.mark.parametrize("status, phrase", [("succeeded", "79,86 ₽"), ("pending", "запрос")])
async def test_refund_shows_only_the_specific_operation_and_opens_it(status, phrase):
    push = AsyncMock()
    repo = AsyncMock()
    repo.create.return_value = SimpleNamespace(id=427)
    await NotificationService().notify_refund_created(
        order=order(status="completed", payment_status="partial_refunded"),
        session=object(), email_service=AsyncMock(), telegram_service=AsyncMock(),
        refund_amount=Decimal("79.86"), refund_status=status,
        notification_repository=repo, web_push_service=push, push_subscription_repository=object(),
    )
    payload = push.send_to_user.await_args.kwargs
    assert payload["url"] == "/profile/orders/51?notice=427"
    assert "FACT-51" in payload["title"]
    assert phrase in payload["body"].lower() and "79,86 ₽" in payload["body"]
    assert "5000" not in payload["body"] and "зачислены" not in payload["body"]
    assert repo.create.await_args.kwargs["message"] == payload["body"]


@pytest.mark.parametrize("prepaid, phrase", [(True, "возврат"), (False, "из резерва")])
@pytest.mark.parametrize("status", ["assembled", "delivering"])
def test_weight_notice_distinguishes_a_smaller_capture_from_a_refund(prepaid, phrase, status):
    current = order(final_price=Decimal("1079.86"), payment_status="paid", delivery_type="pickup" if status == "assembled" else "delivery")
    title, body = order_notice(current, status, previous_total=Decimal("1147.35"), prepaid=prepaid)
    assert "FACT-51" in title and "1079,86 ₽" in body
    assert phrase in body.lower() and "67,49 ₽" in body
    assert len(body) <= 200
    if not prepaid:
        assert "возврат" not in body.lower()
    if status == "assembled":
        assert "Сообщим" in body
    else:
        assert "курьер" in body.lower()


@pytest.mark.asyncio
@pytest.mark.parametrize("paid", [True, False])
async def test_pickup_alert_uses_order_store_slot_and_payment_state(monkeypatch, paid):
    point = AsyncMock(return_value=SimpleNamespace(city="Кизляр", address="улица Мира, 15"))
    slot = AsyncMock(return_value=SimpleNamespace(label=None, start_time=time(9), end_time=time(12)))
    monkeypatch.setattr("source.repositories.pickup_point.PickupPointRepository.get_by_id", point)
    monkeypatch.setattr("source.repositories.delivery_time_slot.DeliveryTimeSlotRepository.get_by_id", slot)
    session, push, inbox = object(), AsyncMock(), AsyncMock()
    inbox.create.return_value = SimpleNamespace(id=57)
    await NotificationService().notify_order_status_changed(
        order=order(status="ready_for_pickup", payment_status="paid" if paid else "unpaid",
                    payment_method="online" if paid else "on_delivery", pickup_point_id=721,
                    delivery_date=date(2027, 1, 1), delivery_time_slot_id=1, comment="Только для магазина"),
        session=session, notification_repository=inbox, email_service=AsyncMock(), telegram_service=AsyncMock(),
        web_push_service=push, push_subscription_repository=object(),
    )
    message = inbox.create.await_args.kwargs["message"]
    assert "Кизляр, улица Мира, 15" in message
    assert "01.01" in message and "09:00–12:00" in message
    assert ("Уже оплачено" if paid else "К оплате 5000,00 ₽") in message
    assert "Только для магазина" not in message and len(message) <= 200
    assert push.send_to_user.await_args.kwargs["body"] == message
    assert push.send_to_user.await_args.kwargs["url"] == "/profile/orders/51?notice=57"
    point.assert_awaited_once_with(session=session, pickup_point_id=721)
    slot.assert_awaited_once_with(session=session, slot_id=1)


@pytest.mark.parametrize("status", ["assembled", "delivering"])
def test_weighed_on_delivery_has_no_bank_debit(status):
    current = order(payment_method="on_delivery", delivery_type="delivery", final_price=Decimal("1852.63"))
    title, text = order_notice(current, status, previous_total=Decimal("1889.75"))
    assert "FACT-51" in title
    assert "к оплате при получении 1852,63 ₽" in text
    assert "37,12 ₽" in text
    assert "списа" not in text and "возврат" not in text
