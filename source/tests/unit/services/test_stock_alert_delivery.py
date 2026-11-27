import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from source.services.notifications import NotificationService
from source.services.stock_alert_delivery import run_stock_alert_delivery
from source.config.settings import settings


@pytest.mark.asyncio
@pytest.mark.parametrize("channel,success", [("email", True), ("email", False), ("sms", True), ("sms", False), ("push", True), ("push", False), ("none", False)])
async def test_stock_alert_is_completed_only_after_a_successful_delivery(channel, success):
    alert = SimpleNamespace(email="audit@example.com" if channel == "email" else None,
                            phone="+79990000003" if channel == "sms" else None,
                            user_id=3, is_notified=False)
    sender = AsyncMock()
    if not success and channel != "push":
        sender.side_effect = RuntimeError("simulated delivery failure")
    kwargs = {"email_service": SimpleNamespace(send_email=sender)} if channel == "email" else \
        {"sms_service": SimpleNamespace(send_message=sender)} if channel == "sms" else \
        {"web_push_service": SimpleNamespace(send_to_user=AsyncMock(return_value=int(success))),
         "push_subscription_repository": object()} if channel == "push" else {}
    result = await NotificationService().notify_stock_replenished(session=None,
        product=SimpleNamespace(name="Тестовый товар", slug="test-product"), stock_alerts=[alert], **kwargs)
    assert result == int(success)
    assert alert.is_notified is success


@pytest.mark.asyncio
async def test_completed_stock_alert_does_not_send_again():
    sender = AsyncMock()
    alert = SimpleNamespace(email="audit@example.com", is_notified=True)
    assert await NotificationService().notify_stock_replenished(session=None,
        product=SimpleNamespace(name="Тест", slug="test"), stock_alerts=[alert],
        email_service=SimpleNamespace(send_email=sender)) == 0
    sender.assert_not_awaited()


@pytest.mark.asyncio
async def test_stock_delivery_loop_retries_batch_failure_and_stops(monkeypatch):
    stop = asyncio.Event()
    calls = []
    async def batch(self, *, session_factory):
        calls.append("batch")
        if len(calls) == 1:
            raise RuntimeError("simulated database outage")
        stop.set()
        return 0
    monkeypatch.setattr("source.services.stock_alert_delivery.StockAlertDeliveryService.process_batch", batch)
    monkeypatch.setattr(settings.stock_alert_delivery, "poll_interval_seconds", 1)
    await asyncio.wait_for(run_stock_alert_delivery(stop_event=stop, session_factory=None), timeout=3)
    assert calls == ["batch", "batch"]


@pytest.mark.parametrize("body", [{}, {"email": None, "phone": None}, {"phone": " "},
                                   {"phone": "abc123"}, {"phone": 79990000000},
                                   {"phone": "+7+9990000000"}])
def test_stock_subscription_rejects_undeliverable_contacts(body):
    from pydantic import ValidationError
    from source.schemas.pydantic.stock_alert import StockAlertSubscribeRequest
    with pytest.raises(ValidationError):
        StockAlertSubscribeRequest(**body)


def test_stock_subscription_normalizes_formatted_phone():
    from source.schemas.pydantic.stock_alert import StockAlertSubscribeRequest
    assert StockAlertSubscribeRequest(phone="8 (999) 000-00-03").phone == "+79990000003"
