import ssl
from email.message import EmailMessage
from unittest.mock import MagicMock

import pytest

from source.config.settings import settings
from source.services.notifications import EmailService


@pytest.mark.parametrize("method", ["_send_message", "_send_email_notification"])
def test_smtp_tls_verifies_provider_certificate_and_hostname(monkeypatch, method):
    smtp = MagicMock()
    factory = MagicMock()
    factory.return_value.__enter__.return_value = smtp
    monkeypatch.setattr("source.services.notifications.smtplib.SMTP", factory)
    monkeypatch.setattr(settings.email_notifications, "use_tls", True)
    getattr(EmailService(), method)(EmailMessage())
    context = smtp.starttls.call_args.kwargs["context"]
    assert context.verify_mode == ssl.CERT_REQUIRED
    assert context.check_hostname is True
    smtp.send_message.assert_called_once()


@pytest.mark.parametrize("legacy", ["absent", "authenticated", "relay"])
def test_auth_mail_transport_uses_host_port_and_credentials_from_one_configuration(monkeypatch, legacy):
    monkeypatch.setattr(settings.smtp, "host", "legacy-smtp.invalid" if legacy != "absent" else "")
    monkeypatch.setattr(settings.smtp, "port", 2587 if legacy != "absent" else 587)
    monkeypatch.setattr(settings.smtp, "user", "legacy-user" if legacy == "authenticated" else "")
    monkeypatch.setattr(settings.smtp, "password", "legacy-password" if legacy == "authenticated" else "")
    monkeypatch.setattr(settings.email_notifications, "enabled", False)
    monkeypatch.setattr(settings.email_notifications, "host", "notification-smtp.invalid")
    monkeypatch.setattr(settings.email_notifications, "port", 2525)
    monkeypatch.setattr(settings.email_notifications, "username", "notification-user")
    monkeypatch.setattr(settings.email_notifications, "password", "notification-password")
    factory = MagicMock()
    smtp = factory.return_value.__enter__.return_value
    monkeypatch.setattr("source.services.notifications.smtplib.SMTP", factory)
    EmailService()._send_message(EmailMessage())
    factory.assert_called_once_with("notification-smtp.invalid" if legacy == "absent" else "legacy-smtp.invalid",
        2525 if legacy == "absent" else 2587, timeout=10)
    if legacy == "relay":
        smtp.login.assert_not_called()
    else:
        smtp.login.assert_called_once_with("notification-user" if legacy == "absent" else "legacy-user",
            "notification-password" if legacy == "absent" else "legacy-password")


@pytest.mark.asyncio
async def test_password_reset_uses_configured_email_fallback_without_event_channel_flag(monkeypatch):
    monkeypatch.setattr(settings.smtp, "host", "")
    monkeypatch.setattr(settings.smtp, "from_email", "")
    monkeypatch.setattr(settings.email_notifications, "enabled", False)
    monkeypatch.setattr(settings.email_notifications, "host", "notification-smtp.invalid")
    monkeypatch.setattr(settings.email_notifications, "from_email", "fallback@example.com")
    messages = []
    service = EmailService()
    monkeypatch.setattr(service, "_send_message", messages.append)
    await service.send_password_reset_email(email="audit@example.com", reset_link="https://example.com/reset-password?token=local-audit")
    assert len(messages) == 1
    assert messages[0]["From"] == "fallback@example.com"
    assert "https://example.com/reset-password?token=local-audit" in messages[0].get_content()
