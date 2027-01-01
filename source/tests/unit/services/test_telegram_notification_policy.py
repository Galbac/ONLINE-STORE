from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from source.config.settings import settings
from source.services.notifications import NotificationService, TelegramNotificationService


@pytest.mark.asyncio
@pytest.mark.parametrize("customer_enabled", [False, True])
@pytest.mark.parametrize("admin_enabled", [False, True])
@pytest.mark.parametrize("channel_enabled", [False, True])
@pytest.mark.parametrize("environment_enabled", [False, True])
async def test_admin_new_order_telegram_respects_event_and_channel_independently_of_customer_event(
    monkeypatch, customer_enabled, admin_enabled, channel_enabled, environment_enabled,
):
    monkeypatch.setattr(settings.telegram, "enabled", environment_enabled)
    monkeypatch.setattr(settings.telegram, "admin_chat_id", "environment-chat")
    stored = SimpleNamespace(notify_customer_order_created=customer_enabled, notify_admin_new_order=admin_enabled,
        telegram_enabled=channel_enabled, telegram_admin_chat_id="audit-admin-chat")
    monkeypatch.setattr("source.repositories.notification.NotificationSettingsRepository.get", AsyncMock(return_value=stored))
    telegram = TelegramNotificationService()
    sent = AsyncMock()
    monkeypatch.setattr(telegram, "send_message", sent)
    order = SimpleNamespace(id=15, user_id=4, order_number="TELEGRAM-15", final_price=Decimal("5000"), customer_email=None)
    await NotificationService().notify_order_created(order=order, session=object(),
        notification_repository=AsyncMock(), email_service=AsyncMock(), telegram_service=telegram)
    if admin_enabled and channel_enabled and environment_enabled:
        sent.assert_awaited_once()
        assert sent.await_args.kwargs["chat_id"] == "audit-admin-chat"
        assert order.order_number in sent.await_args.kwargs["message"]
    else:
        sent.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("channel", ["email", "telegram"])
@pytest.mark.parametrize("enabled", [False, True])
async def test_legacy_notification_test_endpoints_honor_the_saved_channel_switch(monkeypatch, channel, enabled):
    from unittest.mock import Mock
    from email.utils import parseaddr
    from source.errors.notification import NotificationEmailDisabledError, NotificationTelegramDisabledError
    from source.schemas.pydantic.notifications import TestEmailRequest, TestTelegramRequest
    from source.services.notifications import EmailService

    monkeypatch.setattr(settings.email_notifications, "enabled", True)
    monkeypatch.setattr(settings.email_notifications, "host", "audit-smtp.invalid")
    monkeypatch.setattr(settings.email_notifications, "from_email", "environment@example.com")
    monkeypatch.setattr(settings.telegram, "enabled", True)
    monkeypatch.setattr(settings.telegram, "bot_token", "audit-token")
    stored = SimpleNamespace(email_enabled=enabled, email_from="configured@example.com", email_sender_name="Audit sender", telegram_enabled=enabled)
    monkeypatch.setattr("source.repositories.notification.NotificationSettingsRepository.get", AsyncMock(return_value=stored))
    user = SimpleNamespace(id=4)
    log = AsyncMock()
    service = NotificationService()
    transport = Mock()
    if channel == "email":
        email = EmailService()
        monkeypatch.setattr(email, "_send_email_notification", transport)
        action = lambda: service.send_test_email(session=object(), user=user, data=TestEmailRequest(email="audit@example.com"),
            email_service=email, notification_log_repository=log)
    else:
        telegram = TelegramNotificationService()
        monkeypatch.setattr(telegram, "_send_telegram_message", transport)
        action = lambda: service.send_test_telegram(session=object(), user=user, data=TestTelegramRequest(chat_id="12345"),
            telegram_service=telegram, notification_log_repository=log)
    if not enabled:
        with pytest.raises(NotificationEmailDisabledError if channel == "email" else NotificationTelegramDisabledError):
            await action()
        transport.assert_not_called()
        assert log.create.await_args.kwargs["status"] == "failed"
        assert log.create.await_args.kwargs["error_message"]
    else:
        await action()
        transport.assert_called_once()
        assert log.create.await_args.kwargs["status"] == "sent"
        if channel == "email":
            assert parseaddr(transport.call_args.args[0]["From"]) == ("Audit sender", "configured@example.com")


@pytest.mark.asyncio
async def test_failed_admin_telegram_does_not_interrupt_customer_notice_and_push(monkeypatch):
    from source.errors.notification import NotificationSendError

    monkeypatch.setattr(settings.telegram, "enabled", True)
    stored = SimpleNamespace(notify_customer_order_created=True, notify_admin_new_order=True,
        telegram_enabled=True, telegram_admin_chat_id="12345")
    monkeypatch.setattr("source.repositories.notification.NotificationSettingsRepository.get", AsyncMock(return_value=stored))
    telegram = TelegramNotificationService()
    monkeypatch.setattr(telegram, "send_message", AsyncMock(side_effect=NotificationSendError("Synthetic provider failure")))
    notices, push = AsyncMock(), AsyncMock()
    order = SimpleNamespace(id=15, user_id=4, order_number="TELEGRAM-15", final_price=Decimal("5000"), customer_email=None)
    await NotificationService().notify_order_created(order=order, session=object(), notification_repository=notices,
        email_service=AsyncMock(), telegram_service=telegram, web_push_service=push, push_subscription_repository=object())
    notices.create.assert_awaited_once()
    push.send_to_user.assert_awaited_once()


@pytest.mark.asyncio
async def test_admin_telegram_order_details_include_products_contact_and_totals(monkeypatch):
    from datetime import date, time

    monkeypatch.setattr(settings.telegram, "enabled", True)
    monkeypatch.setattr(settings.telegram, "admin_chat_id", "admin")
    telegram = TelegramNotificationService()
    sent = AsyncMock()
    monkeypatch.setattr(telegram, "send_message", sent)
    order = SimpleNamespace(
        order_number="ORD-000002", user_id=4, customer_name="Иван Петров", customer_phone="+70000000000",
        delivery_type="delivery", status="created", payment_method="on_delivery", payment_status="unpaid",
        delivery_price=399, subtotal=1344, discount_amount=Decimal("20.10"), final_price=Decimal("1722.90"),
        comment="Пакет\nбумажный", leave_at_door=True, delivery_date=date(2027, 1, 2),
    )
    item = SimpleNamespace(product_name="Яблоки", quantity=Decimal("0.500"), unit="кг", price=140, final_price=70)
    await telegram.notify_admin_order_created(
        order=order, items=[item], address=SimpleNamespace(city="Махачкала", street="Липовая", house="34", apartment="5"),
        slot=SimpleNamespace(start_time=time(10), end_time=time(11)), store=SimpleNamespace(name="Победа"),
    )
    sent.assert_awaited_once()
    text = sent.await_args.kwargs["message"]
    for part in ("ORD-000002", "Иван Петров", "+70000000000", "Липовая, 34, кв. 5", "Яблоки", "0,5 кг",
                 "−20,10 ₽", "399,00 ₽", "1722,90 ₽", "Пакет бумажный", "Победа", "Не оплачен",
                 "02.01.2027 · 10:00–11:00", "Оставить у двери"):
        assert part in text
    sent.reset_mock()
    order.delivery_type = "pickup"
    await telegram.notify_admin_order_created(order=order, items=[item] * 200)
    messages = [call.kwargs["message"] for call in sent.await_args_list]
    assert len(messages) > 1 and all(len(m.encode("utf-16-le")) <= 8000 and "ORD-000002" in m for m in messages)
    assert sum(m.count("Яблоки") for m in messages) == 200
    assert "Самовывоз" in messages[0] and "Итого" in messages[-1]
