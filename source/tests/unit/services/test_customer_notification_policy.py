from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from source.services.notifications import NotificationService, customer_notification_enabled


EVENTS = ["order_created", "order_status", "payment", "delivery"]


@pytest.mark.asyncio
@pytest.mark.parametrize("event", EVENTS)
@pytest.mark.parametrize("enabled", [False, True, None])
async def test_customer_event_policy_reads_its_persisted_flag(monkeypatch, event, enabled):
    stored = None if enabled is None else SimpleNamespace(**{
        "notify_customer_" + key: enabled if key == event else not enabled for key in EVENTS
    })
    get = AsyncMock(return_value=stored)
    monkeypatch.setattr("source.repositories.notification.NotificationSettingsRepository.get", get)
    session = object()
    assert await customer_notification_enabled(session=session, event=event) is (enabled is not False)
    get.assert_awaited_once_with(session=session)


@pytest.mark.asyncio
async def test_legacy_without_session_uses_default_policy_without_database_access(monkeypatch):
    get = AsyncMock()
    monkeypatch.setattr("source.repositories.notification.NotificationSettingsRepository.get", get)
    assert await customer_notification_enabled(session=None, event="payment") is True
    get.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("method,event", [
    ("notify_order_created", "order_created"),
    ("notify_order_confirmed", "order_status"),
    ("notify_order_cancelled", "order_status"),
    ("notify_order_status_changed", "delivery"),
    ("notify_payment_success", "payment"),
    ("notify_refund_created", "payment"),
])
async def test_disabled_customer_event_skips_in_app_email_and_push(monkeypatch, method, event):
    stored = SimpleNamespace(**{"notify_customer_" + key: key != event for key in EVENTS})
    monkeypatch.setattr("source.repositories.notification.NotificationSettingsRepository.get", AsyncMock(return_value=stored))
    order = SimpleNamespace(id=12, user_id=4, order_number="POLICY-12", status="delivering",
        customer_email="audit@example.com", final_price=Decimal("5000"))
    notices, email, push, telegram = AsyncMock(), AsyncMock(), AsyncMock(), AsyncMock()
    await getattr(NotificationService(), method)(session=object(), order=order,
        notification_repository=notices, email_service=email, telegram_service=telegram,
        web_push_service=push, push_subscription_repository=object())
    notices.create.assert_not_awaited()
    push.send_to_user.assert_not_awaited()
    assert email.mock_calls == []
