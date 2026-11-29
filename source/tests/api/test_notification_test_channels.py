import os
from email.utils import parseaddr
from urllib.parse import urlparse
from uuid import uuid4

import pytest
from sqlalchemy import delete, select

from source.db.models.notification import NotificationLog
from source.tests.api.test_profile_address_concurrency import address_database
from source.tests.api.test_staff_operation_boundaries import staff_api
from source.tests.api.test_telegram_notification_channels import call


@pytest.mark.asyncio
@pytest.mark.parametrize("channel", ["email", "telegram"])
async def test_legacy_notification_channel_off_success_provider_failure_and_recovery(address_database, staff_api, channel):
    factory, _ = address_database
    _, admin = staff_api
    api = os.environ.get("GROCERY_AUDIT_SMTP_API_URL")
    provider = os.environ.get("GROCERY_AUDIT_PROVIDER_URL")
    if not api or not provider:
        pytest.skip("Requires dedicated local SMTP API and provider emulators")
    for url, port in [(api, 18022), (provider, 19120)]:
        parsed = urlparse(url)
        assert parsed.scheme == "http" and parsed.hostname in {"127.0.0.1", "localhost"} and parsed.port == port
    mail_control = "http://127.0.0.1:19253"
    status, original = await call(api, "/api/admin/notifications/settings", token=admin)
    assert status == 200
    recipient = "legacy-channel-" + uuid4().hex + "@example.com" if channel == "email" else "-100" + str(uuid4().int % 10**12).zfill(12)
    fields = ["email_enabled", "email_from", "email_sender_name"] if channel == "email" else ["telegram_enabled", "telegram_admin_chat_id"]
    configuration = {"email_from": "configured@example.com", "email_sender_name": "Audit legacy"} if channel == "email" else {"telegram_admin_chat_id": recipient}

    async def failures(enabled):
        assert (await call(mail_control if channel == "email" else provider, "/control", "POST",
            {"auth_failure": enabled} if channel == "email" else {"telegram_failure": enabled}))[0] == 200

    async def received():
        status, events = await call(mail_control if channel == "email" else provider, "/messages" if channel == "email" else "/events")
        assert status == 200
        if channel == "email":
            return [message for message in events if message["to"] == recipient]
        return [event for event in events if event.get("path", "").startswith("/telegram/") and event.get("body", {}).get("chat_id") == recipient and event.get("body", {}).get("text") == "Legacy channel test"]

    observed = []
    try:
        for enabled, failed in [(False, False), (True, False), (True, True), (True, False)]:
            status, _ = await call(api, "/api/admin/notifications/settings", "PATCH", configuration | {channel + "_enabled": enabled}, admin)
            assert status == 200
            await failures(failed)
            body = {"email": recipient, "subject": "Legacy channel", "message": "Legacy channel test"} if channel == "email" else {"chat_id": recipient, "message": "Legacy channel test"}
            status, response = await call(api, "/api/notifications/test-" + channel, "POST", body, admin)
            if status >= 400:
                assert isinstance(response["detail"], str) and "Traceback" not in response["detail"]
            messages = await received()
            if channel == "email":
                for message in messages:
                    assert parseaddr(message["from"]) == ("Audit legacy", "configured@example.com")
                    assert message["tls"] is True and message["authenticated"] is True
            observed.append((status, len(messages)))
        assert observed == [(409 if channel == "email" else 503, 0), (200, 1), (502, 1 if channel == "email" else 2), (200, 2 if channel == "email" else 3)]
        async with factory() as session:
            logs = (await session.scalars(select(NotificationLog).where(NotificationLog.recipient == recipient).order_by(NotificationLog.id))).all()
            assert [log.status for log in logs] == ["failed", "sent", "failed", "sent"]
            assert all(log.error_message for log in logs if log.status == "failed")
        if channel == "telegram":
            status, result = await call(api, "/api/notifications/test-telegram", "POST", {"message": "Legacy default recipient"}, admin)
            assert status == 200 and result["chat_id"] == recipient
    finally:
        await failures(False)
        assert (await call(api, "/api/admin/notifications/settings", "PATCH", {field: original[field] for field in fields}, admin))[0] == 200
        async with factory() as session:
            await session.execute(delete(NotificationLog).where(NotificationLog.recipient == recipient))
            await session.commit()
