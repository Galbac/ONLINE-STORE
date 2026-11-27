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
