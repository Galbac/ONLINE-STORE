import hashlib
import json
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from source.config.settings import settings
from source.errors.auth import (
    InvalidPaymentWebhookPayloadError, InvalidPaymentWebhookSignatureError,
    OrderStatusTransitionError, PaymentProviderCreateError,
)
from source.services import tbank
from source.services.assembly_payment import apply_weights, settle_assembly
from source.services.payment import PaymentProviderService
from source.tests.unit.services.test_payment_service import (
    build_order, build_payment, execute_cancel_payment, execute_get_payment_detail, execute_webhook,
)


_http_request = tbank.request


@pytest.fixture(autouse=True)
def credentials(monkeypatch):
    monkeypatch.setattr(settings.payments, "tbank_mode", "sandbox")
    monkeypatch.setattr(settings.payments, "tbank_terminal_key", "test")
    monkeypatch.setattr(settings.payments, "tbank_password", "private")
    monkeypatch.setattr(settings.payments, "tbank_capture_mode", "manual")
    monkeypatch.setattr(settings.payments, "webhook_url", "https://example.org/api/payments/webhook")
    monkeypatch.setattr(settings.payments, "return_url", "https://example.org/ok")
    monkeypatch.setattr(settings.payments, "currency", "RUB")
    monkeypatch.setattr(settings.payments, "tbank_store_id", None)
    monkeypatch.setattr(settings.payments, "fail_url", "https://example.org/fail")
    monkeypatch.setattr(tbank, "request", AsyncMock(side_effect=AssertionError("Unexpected bank request")))


def payment(status="pending"):
    p = build_payment(status=status)
    p.provider = "tbank"
    p.provider_payment_id = tbank.provider_prefix() + "123"
    return p


def body(status="CONFIRMED", **overrides):
    data = dict(TerminalKey="test", OrderId=tbank.order_reference(500), PaymentId=123, Success=True, ErrorCode="0",
                Status=status, Amount=265000, Pan="123***", **{"object": {}})
    data.update(overrides)
    data["Token"] = tbank.token(data, "private")
    return json.dumps(data).encode()


def test_signature_and_modes(monkeypatch):
    data = dict(TerminalKey="test", Success=True, Amount=100, DATA={"x": 1}, Receipt={}, Token="old")
    assert tbank.token(data, "private") == hashlib.sha256(b"100privatetruetest").hexdigest()
    assert tbank.configured()
    monkeypatch.setattr(settings.payments, "tbank_mode", "disabled")
    assert not tbank.configured()
    monkeypatch.setattr(settings.payments, "tbank_mode", "demo")
    assert not tbank.configured()
    monkeypatch.setattr(settings.payments, "tbank_terminal_key", "123DEMO")
    assert tbank.configured()
    monkeypatch.setattr(settings.payments, "tbank_mode", "live")
    assert not tbank.configured()


@pytest.mark.parametrize("bad", ["https://securepay.tinkoff.ru.evil.org", "https://evil@securepay.tinkoff.ru",
                                 "http://securepay.tinkoff.ru", "https://securepayments.tinkoff.ru:444",
                                 "https://securepay.tinkoff.ru@evil.org", None])
def test_no_untrusted_redirect(bad):
    assert not tbank.valid_url(bad, form=True)


@pytest.mark.asyncio
@pytest.mark.parametrize("sbp,kind", [(True, "O"), (False, "T")])
async def test_init(monkeypatch, sbp, kind):
    response = dict(Status="NEW", Amount=10010, PaymentId="123", PaymentURL="https://securepayments.tinkoff.ru/abc")
    api = AsyncMock(return_value=response)
    monkeypatch.setattr(tbank, "request", api)
    result = await PaymentProviderService().create_payment(
        payment_id=500, provider="tbank", amount=Decimal("100.10"), description="Заказ", order_number="ORD",
        currency="RUB", return_url="https://example.org/ok", webhook_url="https://example.org/hook", sbp=sbp,
    )
    assert result.provider_payment_id == tbank.provider_prefix() + "123"
    assert result.payment_url == response["PaymentURL"]
    assert api.call_args.kwargs["PayType"] == kind
    assert api.call_args.kwargs["OrderId"] == tbank.order_reference(500)
    assert api.call_args.kwargs["Amount"] == 10010


@pytest.mark.asyncio
async def test_rejection_is_clear_before_the_order_number_and_delivered_once(monkeypatch):
    monkeypatch.setattr("source.repositories.notification.NotificationSettingsRepository.get", AsyncMock(return_value=None))
    notices = AsyncMock()
    notices.create.return_value = SimpleNamespace(id=42)
    push = AsyncMock()
    order = build_order()
    p = payment()
    event = body("REJECTED", Success=False, ErrorCode="1")
    first = await execute_webhook(body=event, order=order, payment=p, notices=notices, web_push=push)
    await execute_webhook(
        body=event, order=order, payment=p, log_repository=first.log_repository, notices=notices, web_push=push,
    )
    notices.create.assert_awaited_once()
    push.send_to_user.assert_awaited_once()
    data = push.send_to_user.await_args.kwargs
    assert data["url"] == "/profile/orders/101?notice=42"
    assert data["title"] == "Ошибка оплаты · ORD-000101"
    assert "2650,00 ₽" in data["body"] and "оплатить снова" in data["body"]


@pytest.mark.asyncio
@pytest.mark.parametrize("webhook_first", [True, False])
@pytest.mark.parametrize(("status", "heading"), [
    ("REVERSED", "Платёж отменён"),
    ("REJECTED", "Ошибка оплаты"),
    ("AUTHORIZED", "Деньги в резерве"),
])
async def test_payment_notice_does_not_depend_on_who_learns_the_result_first(monkeypatch, webhook_first, status, heading):
    monkeypatch.setattr("source.repositories.notification.NotificationSettingsRepository.get", AsyncMock(return_value=None))
    monkeypatch.setattr(tbank, "state", AsyncMock(return_value={"Amount": 265000, "Status": status}))
    notices = AsyncMock()
    notices.create.return_value = SimpleNamespace(id=46)
    history = AsyncMock()
    push = AsyncMock()
    order = build_order(status="new" if status == "REVERSED" else "pending_payment")
    p = payment("waiting_for_capture" if status == "REVERSED" else "pending")

    async def poll():
        await execute_get_payment_detail(
            order=order, payment=p, history_repository=history, notification_repository=notices, web_push_service=push,
            push_subscription_repository=AsyncMock(),
        )

    async def notify():
        await execute_webhook(
            body=body(status, Success=status != "REJECTED"),
            payment=p, order=order, history_repository=history, notices=notices, web_push=push,
        )

    first, second = (notify, poll) if webhook_first else (poll, notify)
    await first()
    await second()
    await poll()
    notices.create.assert_awaited_once()
    push.send_to_user.assert_awaited_once()
    stored = notices.create.await_args.kwargs
    sent = push.send_to_user.await_args.kwargs
    if status == "REVERSED":
        history.create.assert_awaited_once()
        row = history.create.await_args.kwargs
        assert row["old_status"] == "new" and row["status"] == "pending_payment"
        assert row["changed_by"] is None and "отменён" in row["comment"]
        assert p.cancelled_at is not None
    if status == "REJECTED":
        history.create.assert_not_awaited()
    assert sent["url"] == "/profile/orders/101?notice=46"
    assert stored["title"] == sent["title"] == f"{heading} · ORD-000101"
    assert stored["message"] == sent["body"]
    assert "2650,00 ₽" in sent["body"]
    if status == "AUTHORIZED":
        assert "после сборки" in sent["body"]
        assert "получена" not in sent["body"]
    else:
        assert "оплатить снова" in sent["body"]


@pytest.mark.asyncio
async def test_cancel_reverts_reservation_and_records_actor_once(monkeypatch):
    order = build_order(status="confirmed", payment_status="waiting_for_capture")
    p = payment("waiting_for_capture")
    history = AsyncMock()
    monkeypatch.setattr(tbank, "cancel", AsyncMock())
    await execute_cancel_payment(order=order, payment=p, order_status_history_repository=history)
    await execute_webhook(body=body("REVERSED"), order=order, payment=p, history_repository=history)
    assert order.status == "pending_payment" and order.payment_status == "unpaid"
    history.create.assert_awaited_once()
    row = history.create.await_args.kwargs
    assert row["old_status"] == "confirmed" and row["status"] == "pending_payment"
    assert row["changed_by"] == order.user_id
    assert "отменён" in row["comment"] and str(p.id) in row["comment"]
    assert p.cancelled_at is not None


@pytest.mark.asyncio
async def test_signed_notifications_and_replay():
    order = build_order()
    p = payment()
    first = await execute_webhook(body=body("AUTHORIZED"), order=order, payment=p)
    assert first.response.message == "OK"
    assert order.status == "new" and order.payment_status == "waiting_for_capture"
    paid = await execute_webhook(body=body(), order=order, payment=p)
    assert order.payment_status == "paid" and p.status == "paid"
    assert len(paid.notification_service.payment_success) == 1
    for status in ("CONFIRMED", "AUTHORIZED", "REVERSED"):
        duplicate = await execute_webhook(body=body(status), order=order, payment=p, log_repository=paid.log_repository)
        assert duplicate.response.message == "OK"
        assert not duplicate.notification_service.payment_success
        assert order.payment_status == "paid"
    event = PaymentProviderService().parse_webhook_event(raw_body=body())
    assert not {"Token", "Pan"}.intersection(event.payload)


@pytest.mark.asyncio
async def test_webhook_must_match():
    with pytest.raises(InvalidPaymentWebhookSignatureError):
        await execute_webhook(body=body().replace(b"265000", b"265001"), payment=payment())
    for payload in (body(OrderId="501"), body(PaymentId="124"), body(Amount=1), body(Success=False)):
        with pytest.raises(InvalidPaymentWebhookPayloadError):
            await execute_webhook(body=payload, payment=payment())


@pytest.mark.asyncio
async def test_capture_and_recovery(monkeypatch):
    p = payment("waiting_for_capture")
    result = dict(Status="CONFIRMED", Amount=260000, PaymentId="123", OrderId=tbank.order_reference(500))
    api = AsyncMock(side_effect=[dict(result, Status="AUTHORIZED", Amount=265000), result, result])
    monkeypatch.setattr(tbank, "request", api)
    with pytest.raises(PaymentProviderCreateError):
        await tbank.capture(p, Decimal("2650.01"))
    await tbank.capture(p, Decimal(2600))
    await tbank.capture(p, Decimal(2600))
    assert [c.args[0] for c in api.call_args_list] == ["GetState", "Confirm", "GetState"]
    assert api.call_args_list[1].kwargs["Amount"] == 260000


@pytest.mark.asyncio
async def test_cancel_cannot_refund_captured_payment(monkeypatch):
    api = AsyncMock(return_value=dict(Status="CONFIRMED", Amount=265000, PaymentId="123", OrderId=tbank.order_reference(500)))
    monkeypatch.setattr(tbank, "request", api)
    with pytest.raises(PaymentProviderCreateError):
        await tbank.cancel(payment())
    assert api.await_count == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("remaining", [0, 20000])
async def test_refund_checks_balance(monkeypatch, remaining):
    status = "PARTIAL_REFUNDED" if remaining else "REFUNDED"
    api = AsyncMock(side_effect=[
        dict(Status="CONFIRMED", Amount=265000, PaymentId="123", OrderId=tbank.order_reference(500)),
        dict(Status=status, NewAmount=remaining),
        dict(Status=status, Amount=remaining, PaymentId="123", OrderId=tbank.order_reference(500)),
    ])
    monkeypatch.setattr(tbank, "request", api)
    p = payment("paid")
    amount = Decimal(265000 - remaining) / 100
    key = await tbank.refund(p, amount, Decimal(0))
    assert key == "tbank-" + api.call_args.kwargs["MerchRefundId"]
    with pytest.raises(PaymentProviderCreateError):
        await tbank.refund(p, amount, Decimal(0))
    assert api.await_count == 3


def test_weight_calculation():
    line = SimpleNamespace(id=1, product_id=2, product_type="weight", price=Decimal("399"), old_price=Decimal("449"),
                           quantity=Decimal("1"), total_price=Decimal("449"), final_price=Decimal("399"),
                           discount_amount=Decimal("50"))
    order = SimpleNamespace(subtotal=Decimal("449"), discount_amount=Decimal("50"), final_price=Decimal("429"),
                            delivery_price=Decimal("50"))
    for weights in ({1: Decimal("1.01")}, {2: Decimal("0.6")}, {1: Decimal(0)}):
        with pytest.raises(OrderStatusTransitionError):
            apply_weights(order, [line], weights)
    released = apply_weights(order, [line], {1: Decimal("0.825")})
    assert released[0].quantity == Decimal("0.175")
    assert line.final_price == Decimal("329.18")
    assert order.final_price == Decimal("359.18")
    assert order.subtotal - order.discount_amount == line.final_price


@pytest.mark.asyncio
async def test_assembly_confirms_once(monkeypatch):
    p = payment("waiting_for_capture")
    order = build_order(payment_status=p.status, status="assembling")
    monkeypatch.setattr("source.services.assembly_payment.PaymentRepository.get_by_order_id", AsyncMock(return_value=p))
    capture = AsyncMock()
    monkeypatch.setattr(tbank, "capture", capture)
    await settle_assembly(AsyncMock(), order, {})
    assert order.payment_status == p.status == "paid"
    await settle_assembly(AsyncMock(), order, {})
    capture.assert_awaited_once_with(p, order.final_price)


@pytest.mark.asyncio
async def test_sandbox_payment_is_not_valid_after_mode_change(monkeypatch):
    signed = body()
    p = payment()
    p.payment_url = "https://securepayments.tinkoff.ru/abc"
    assert tbank.pending_url(p) == p.payment_url
    monkeypatch.setattr(settings.payments, "tbank_mode", "live")
    assert tbank.pending_url(p) is None
    with pytest.raises(InvalidPaymentWebhookPayloadError):
        tbank.notification(json.loads(signed))
    with pytest.raises(PaymentProviderCreateError):
        await tbank.state(p)
    tbank.request.assert_not_called()


@pytest.mark.asyncio
async def test_public_settings_require_complete_terminal_and_matching_store(monkeypatch):
    from source.api.api_v1.views.public_settings import get_public_store_settings
    from source.db.models.store_settings import StoreSettings

    obj = StoreSettings(shop_name="Победа", payment_provider="tbank", online_payment_enabled=True, promo_codes_enabled=False)
    repo = AsyncMock()
    repo.get_or_create_default.return_value = obj, False
    cfg = settings.payments
    monkeypatch.setattr(cfg, "tbank_store_id", 5)
    view = getattr(get_public_store_settings, "__dishka_orig_func__", get_public_store_settings)

    async def enabled(store_id):
        response = await view(session=SimpleNamespace(info={"store_id": store_id}), settings_repository=repo)
        return response.online_payment_enabled

    assert await enabled(5)
    assert not await enabled(4)
    monkeypatch.setattr(cfg, "webhook_url", "https://api.site.ru/api/payments/webhook")
    assert not await enabled(5)
    monkeypatch.setattr(cfg, "webhook_url", "https://example.org/hook")
    monkeypatch.setattr(cfg, "tbank_password", "")
    assert not await enabled(5)


@pytest.mark.asyncio
async def test_transport_signs_and_rejects_redirects(monkeypatch):
    client = MagicMock()
    session = client.return_value.__aenter__.return_value
    session.post = MagicMock()
    response = session.post.return_value.__aenter__.return_value
    response.status = 200
    data = dict(Success=True, ErrorCode="0", TerminalKey="test", PaymentId=123, Status="NEW")
    response.json = AsyncMock(return_value=data)
    monkeypatch.setattr(tbank.aiohttp, "ClientSession", client)
    assert await _http_request("GetState", PaymentId="123") == data
    args, kwargs = session.post.call_args
    assert args == ("https://rest-api-test.tinkoff.ru/v2/GetState",)
    assert kwargs["allow_redirects"] is False
    assert kwargs["json"] == dict(TerminalKey="test", PaymentId="123",
                                  Token=hashlib.sha256(b"private123test").hexdigest())
    for status in (302, 503):
        response.status = status
        with pytest.raises(PaymentProviderCreateError):
            await _http_request("GetState", PaymentId="123")
    response.status = 200
    with pytest.raises(PaymentProviderCreateError):
        await _http_request("GetState", PaymentId="124")


@pytest.mark.asyncio
async def test_reversal_while_assembling():
    order = build_order(status="assembling", payment_status="waiting_for_capture")
    await execute_webhook(body=body("REVERSED"), order=order, payment=payment("waiting_for_capture"))
    assert order.status == "pending_payment" and order.payment_status == "unpaid"


def test_weight_payload():
    from source.schemas.pydantic.order import AssemblyRequest

    assert AssemblyRequest.model_validate_json('{"weights":{"12":"0.825"}}').weights == {12: Decimal("0.825")}
    with pytest.raises(ValueError):
        AssemblyRequest.model_validate_json('{"weights":{"12":"0.8255"}}')


@pytest.mark.asyncio
async def test_prepaid_order_returns_weight_difference(monkeypatch):
    from source.services import assembly_payment

    p = payment("paid")
    order = build_order(payment_status="paid", status="assembling")
    order.fulfilling_store_id = 5
    order.delivery_price = Decimal(0)
    order.subtotal = order.final_price
    order.discount_amount = Decimal(0)
    line = SimpleNamespace(id=4, product_id=33, product_type="weight", quantity=Decimal(1), price=Decimal(200),
                           total_price=Decimal(200), final_price=Decimal(200), discount_amount=Decimal(0), old_price=None)
    monkeypatch.setattr(assembly_payment.PaymentRepository, "get_by_order_id", AsyncMock(return_value=p))
    monkeypatch.setattr(assembly_payment.OrderItemRepository, "get_by_order_id", AsyncMock(return_value=[line]))
    monkeypatch.setattr(assembly_payment.ProductRepository, "get_by_ids", AsyncMock(return_value=[SimpleNamespace(id=33)]))
    release = AsyncMock()
    record = AsyncMock()
    refund = AsyncMock(return_value="tbank-refund")
    monkeypatch.setattr(assembly_payment.StockService, "release_reserved_items", release)
    monkeypatch.setattr(assembly_payment.RefundRepository, "create", record)
    monkeypatch.setattr(tbank, "refund", refund)
    await settle_assembly(AsyncMock(), order, {4: Decimal("0.75")})
    assert order.final_price == Decimal(2600) and p.amount == Decimal(2650)
    assert p.refund_status == "partial_refunded" and order.payment_status == "paid"
    assert release.call_args.kwargs["order_items"][0].quantity == Decimal("0.25")
    refund.assert_awaited_once_with(p, Decimal(50), Decimal(0))
    assert record.call_args.kwargs["amount"] == Decimal(50)
    assert record.call_args.kwargs["provider_refund_id"] == "tbank-refund"
