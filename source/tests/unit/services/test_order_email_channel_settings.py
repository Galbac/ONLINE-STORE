from decimal import Decimal
from email.utils import parseaddr
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from source.config.settings import settings
from source.services.notifications import EmailService, NotificationService


@pytest.mark.asyncio
@pytest.mark.parametrize("enabled", [False, True])
@pytest.mark.parametrize("legacy_smtp", [False, True])
@pytest.mark.parametrize("environment_enabled", [False, True])
@pytest.mark.parametrize("method", ["notify_order_created", "notify_order_confirmed", "notify_order_status_changed",
    "notify_order_cancelled", "notify_payment_success", "notify_refund_created"])
async def test_customer_order_email_uses_notification_channel_and_admin_sender(monkeypatch, enabled, legacy_smtp, environment_enabled, method):
    monkeypatch.setattr(settings.email_notifications, "enabled", environment_enabled)
    monkeypatch.setattr(settings.email_notifications, "host", "notification-smtp.invalid")
    monkeypatch.setattr(settings.email_notifications, "from_email", "environment@example.com")
    monkeypatch.setattr(settings.smtp, "host", "auth-smtp.invalid" if legacy_smtp else "")
    monkeypatch.setattr(settings.smtp, "from_email", "auth@example.com")
    stored = SimpleNamespace(notify_customer_order_created=True, notify_customer_order_status=True,
        notify_customer_payment=True, notify_customer_delivery=True, email_enabled=enabled,
        email_from="configured@example.com", email_sender_name="Audit store")
    monkeypatch.setattr("source.repositories.notification.NotificationSettingsRepository.get", AsyncMock(return_value=stored))
    messages = []
    channel = Mock(side_effect=messages.append)
    auth_channel = Mock(side_effect=messages.append)
    monkeypatch.setattr(EmailService, "_send_email_notification", channel)
    monkeypatch.setattr(EmailService, "_send_message", auth_channel)
    order = SimpleNamespace(id=13, user_id=4, order_number="CHANNEL-13", status="assembling", final_price=Decimal("5000"), customer_email="buyer@example.com")
    notices = AsyncMock()

    await getattr(NotificationService(), method)(order=order, session=object(),
        notification_repository=notices, email_service=EmailService(), telegram_service=AsyncMock())

    notices.create.assert_awaited_once()
    assert len(messages) == int(enabled and environment_enabled)
    auth_channel.assert_not_called()
    if enabled and environment_enabled:
        assert parseaddr(messages[0]["From"]) == ("Audit store", "configured@example.com")
        assert messages[0]["To"] == "buyer@example.com"
        assert "CHANNEL-13" in messages[0].get_content()
