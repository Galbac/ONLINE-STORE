import asyncio
import json
from io import BytesIO
from decimal import Decimal

import pytest
from fastapi.exceptions import RequestValidationError
from starlette.routing import Match

from main import validation_exception_handler
from source.api.api_v1.views.payments import router
from source.config.settings import settings
from source.errors.notification import NotificationSendError
from source.errors.auth import PaymentConfirmationAmountMismatchError
from source.errors.auth import OrderAlreadyPaidError
from source.services.notifications import TelegramNotificationService


def test_payment_get_callback_is_routed_without_customer_auth():
    scope={"type":"http","path":"/payments/webhook","method":"GET","root_path":""}
    matched=next(route for route in router.routes if route.matches(scope)[0]==Match.FULL)
    assert matched.path=="/payments/webhook"
    assert matched.endpoint.__name__=="process_payment_webhook"


@pytest.mark.asyncio
@pytest.mark.parametrize("amount",[Decimal("0.01"),Decimal("99999")])
async def test_partial_or_excess_capture_cannot_mark_full_order_paid(monkeypatch,amount):
    from source.tests.unit.services.test_payment_service import execute_confirm_payment
    monkeypatch.setattr(settings.payments,"capture_mode","manual")
    with pytest.raises(PaymentConfirmationAmountMismatchError):await execute_confirm_payment(amount=amount)


@pytest.mark.parametrize("status",["refunded","partial_refunded"])
def test_order_with_refund_cannot_be_charged_again(status):
    from types import SimpleNamespace
    from source.services.order import OrderService
    user=SimpleNamespace(id=1,is_active=True,is_deleted=False)
    order=SimpleNamespace(user_id=1,payment_method="online",payment_status=status,status="new")
    with pytest.raises(OrderAlreadyPaidError):OrderService().validate_order_for_payment(order=order,user=user)


def test_validation_errors_do_not_echo_private_files_or_passwords():
    response=asyncio.run(validation_exception_handler(None,RequestValidationError([
        {"type":"too_long","loc":("body","attachments"),"msg":"Too long","input":"private-photo-or-password"},
    ])))
    assert response.status_code==400
    assert "private-photo-or-password" not in response.body.decode()
    assert "input" not in json.loads(response.body)["detail"][0]


@pytest.mark.parametrize("body",[b'{"ok":false}',b'not-json',b'[]'])
def test_telegram_http_200_rejection_is_not_reported_as_sent(monkeypatch,body):
    response=BytesIO(body);response.status=200
    monkeypatch.setattr("source.services.notifications.urlopen",lambda *args,**kwargs:response)
    monkeypatch.setattr(settings.telegram,"bot_token","test-token")
    with pytest.raises(NotificationSendError):TelegramNotificationService()._send_telegram_message("audit","test")
