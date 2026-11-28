import re

import pytest

from source.config.settings import settings
from source.services.notifications import EmailService


@pytest.mark.asyncio
@pytest.mark.parametrize("ttl,expected", [(300, r"\b5 мин(?:\.|ут)"), (600, r"\b10 мин(?:\.|ут)"), (125, r"\b125 сек(?:\.|унд)")])
async def test_registration_email_matches_the_actual_otp_lifetime(monkeypatch, ttl, expected):
    monkeypatch.setattr(settings.register_otp, "otp_ttl_seconds", ttl)
    monkeypatch.setattr(settings.smtp, "host", "localhost")
    messages = []
    service = EmailService()
    monkeypatch.setattr(service, "_send_message", messages.append)
    await service.send_register_otp_email(email="otp-audit@example.com", code="1234")
    assert len(messages) == 1
    message = messages[0]
    for content_type in ["plain", "html"]:
        body = message.get_body(preferencelist=(content_type,)).get_content()
        assert re.search(expected, body)
        assert "1234" in body
        if ttl != 600:
            assert "10 минут" not in body
