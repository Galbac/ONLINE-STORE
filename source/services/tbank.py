"""Эквайринг Т-Банка через размещённую у банка платёжную форму."""
import hashlib
import hmac
import json
import re
from decimal import Decimal
from urllib.parse import urlsplit
from uuid import NAMESPACE_URL, uuid5

import aiohttp

from source.config.settings import settings
from source.errors.auth import (
    InvalidPaymentWebhookPayloadError,
    InvalidPaymentWebhookSignatureError,
    PaymentProviderCreateError,
)

FORM_HOSTS = {
    "securepay.tinkoff.ru", "securepayments.tinkoff.ru", "rest-api-test.tinkoff.ru",
    "securepay.tbank.ru", "securepayments.tbank.ru", "pay.tbank.ru",
}
STATUSES = {
    "AUTHORIZED": "waiting_for_capture",
    "CONFIRMED": "paid",
    "CANCELED": "cancelled",
    "REVERSED": "cancelled",
    "DEADLINE_EXPIRED": "cancelled",
    "REJECTED": "failed",
}


def configured() -> bool:
    cfg = settings.payments
    return bool(
        cfg.tbank_mode != "disabled" and cfg.tbank_terminal_key and cfg.tbank_password
        and (cfg.tbank_mode == "demo") == cfg.tbank_terminal_key.upper().endswith("DEMO")
    )


def ready() -> bool:
    cfg = settings.payments
    return configured() and cfg.currency == "RUB" and all(
        map(valid_url, (cfg.return_url, cfg.fail_url, cfg.webhook_url))
    )


def available_for_store(store_id: int | None) -> bool:
    allowed = settings.payments.tbank_store_id
    return ready() and (allowed is None or allowed == store_id)


def provider_prefix() -> str:
    # У тестового и рабочего окружений могут совпасть номера платежей.
    cfg = settings.payments
    scope = hashlib.sha256(f"{cfg.tbank_mode}:{cfg.tbank_terminal_key}".encode()).hexdigest()[:10]
    return f"tbank-{scope}-"


def order_reference(payment_id) -> str:
    return f"{provider_prefix().removeprefix('tbank-')}{payment_id}"


def pending_url(payment):
    if payment.status != "pending":
        return None
    url = getattr(payment, "payment_url", None)
    if getattr(payment, "provider", None) == "tbank" and (
        not ready() or not (payment.provider_payment_id or "").startswith(provider_prefix())
        or not valid_url(url, form=True)
    ):
        return None
    return url


def token(data: dict, password: str) -> str:
    params = {**data, "Password": password}
    parts = []
    for key, value in sorted(params.items()):
        if key == "Token" or isinstance(value, (dict, list)) or value is None:
            continue
        parts.append(str(value).lower() if isinstance(value, bool) else str(value))
    return hashlib.sha256("".join(parts).encode()).hexdigest()


def kopecks(amount: Decimal) -> int:
    cents = amount * 100
    if not cents.is_finite() or cents <= 0 or cents != int(cents):
        raise PaymentProviderCreateError
    return int(cents)


def valid_url(url, *, form=False):
    try:
        parts = urlsplit(url)
        return (
            parts.scheme == "https" and bool(parts.hostname) and parts.username is None
            and parts.port in (None, 443) and "\\" not in url
            and (parts.hostname in FORM_HOSTS if form else parts.hostname not in {"api.site.ru", "site.ru"})
        )
    except (TypeError, ValueError, AttributeError):
        return False


async def request(method: str, **params) -> dict:
    cfg = settings.payments
    if not configured():
        raise PaymentProviderCreateError
    host = "rest-api-test.tinkoff.ru" if cfg.tbank_mode == "sandbox" else "securepay.tinkoff.ru"
    body = {"TerminalKey": cfg.tbank_terminal_key, **params}
    body["Token"] = token(body, cfg.tbank_password)
    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=12)) as client:
            async with client.post(
                f"https://{host}/v2/{method}", json=body, allow_redirects=False
            ) as response:
                if response.status != 200:
                    raise PaymentProviderCreateError
                data = await response.json()
    except (aiohttp.ClientError, TimeoutError, ValueError) as error:
        raise PaymentProviderCreateError from error
    if (
        not isinstance(data, dict) or data.get("Success") is not True
        or str(data.get("ErrorCode")) != "0"
        or data.get("TerminalKey") != cfg.tbank_terminal_key
        or not re.fullmatch(r"[1-9][0-9]{0,19}", str(data.get("PaymentId")))
        or any(str(data.get(key)) != str(params[key]) for key in ("OrderId", "PaymentId") if key in params)
        or not isinstance(data.get("Status"), str)
    ):
        raise PaymentProviderCreateError
    return data


async def initiate(*, payment_id, amount, currency, description, webhook_url, return_url, sbp):
    cfg = settings.payments
    if not payment_id or currency != "RUB" or not all(map(valid_url, (webhook_url, return_url, cfg.fail_url))):
        raise PaymentProviderCreateError
    cents = kopecks(amount)
    data = await request(
        "Init", Amount=cents, OrderId=order_reference(payment_id), Description=description[:140],
        PayType="O" if sbp or cfg.tbank_capture_mode == "automatic" else "T",
        NotificationURL=webhook_url, SuccessURL=return_url, FailURL=cfg.fail_url,
    )
    if (
        data["Status"] != "NEW" or data.get("Amount") != cents
        or not valid_url(data.get("PaymentURL"), form=True) or len(data["PaymentURL"]) > 500
    ):
        raise PaymentProviderCreateError
    return provider_prefix() + str(data["PaymentId"]), data["PaymentURL"]


async def state(payment):
    prefix = provider_prefix()
    if not (payment.provider_payment_id or "").startswith(prefix):
        raise PaymentProviderCreateError
    remote_id = payment.provider_payment_id.removeprefix(prefix)
    data = await request("GetState", PaymentId=remote_id)
    if str(data.get("OrderId")) != order_reference(payment.id) or payment.currency != "RUB":
        raise PaymentProviderCreateError
    return data


async def capture(payment, amount):
    cents = kopecks(amount)
    if amount > payment.amount:
        raise PaymentProviderCreateError
    data = await state(payment)
    # Повтор после потери ответа Confirm не должен инициировать ещё одно списание.
    if data["Status"] == "AUTHORIZED" and data.get("Amount") == kopecks(payment.amount):
        data = await request("Confirm", PaymentId=str(data["PaymentId"]), Amount=cents)
    if data["Status"] != "CONFIRMED" or data.get("Amount") != cents:
        raise PaymentProviderCreateError


async def cancel(payment):
    data = await state(payment)
    if data["Status"] in {"NEW", "FORM_SHOWED", "AUTHORIZED"} and data.get("Amount") == kopecks(payment.amount):
        data = await request("Cancel", PaymentId=str(data["PaymentId"]))
    if data["Status"] not in {"CANCELED", "REVERSED", "DEADLINE_EXPIRED"}:
        raise PaymentProviderCreateError


async def refund(payment, amount, already_refunded):
    cents = kopecks(amount)
    balance = kopecks(payment.amount - already_refunded)
    data = await state(payment)
    if data["Status"] not in {"CONFIRMED", "PARTIAL_REFUNDED"} or data.get("Amount") != balance or cents > balance:
        raise PaymentProviderCreateError
    operation = uuid5(NAMESPACE_URL, f"tbank:{payment.id}:{balance}:{cents}").hex
    result = await request("Cancel", PaymentId=str(data["PaymentId"]), Amount=cents, MerchRefundId=operation)
    if (
        result["Status"] != ("REFUNDED" if balance == cents else "PARTIAL_REFUNDED")
        or result.get("NewAmount") != balance - cents
    ):
        raise PaymentProviderCreateError
    return f"tbank-{operation}"


def notification(payload):
    cfg = settings.payments
    signature = payload.get("Token")
    if (
        not configured() or payload.get("TerminalKey") != cfg.tbank_terminal_key
        or not isinstance(signature, str) or not signature.isascii() or "Password" in payload
        or not hmac.compare_digest(token(payload, cfg.tbank_password), signature)
    ):
        raise InvalidPaymentWebhookSignatureError
    status = payload.get("Status")
    reference = str(payload.get("OrderId"))
    local_id, remote_id = reference.rsplit("-", 1)[-1], str(payload.get("PaymentId"))
    cents = payload.get("Amount")
    if (
        not isinstance(status, str) or not re.fullmatch(r"[A-Z_]{1,40}", status)
        or reference != order_reference(local_id)
        or not re.fullmatch(r"[1-9][0-9]{0,18}", local_id) or int(local_id) >= 2**63
        or not re.fullmatch(r"[1-9][0-9]{0,19}", remote_id)
        or type(cents) is not int or cents < 0 or type(payload.get("Success")) is not bool
        or (status in {"AUTHORIZED", "CONFIRMED", "REFUNDED", "PARTIAL_REFUNDED"}
            and (payload["Success"] is not True or str(payload.get("ErrorCode")) != "0"))
    ):
        raise InvalidPaymentWebhookPayloadError
    kind = {
        "paid": "payment.succeeded", "waiting_for_capture": "payment.waiting_for_capture",
        "failed": "payment.failed", "cancelled": "payment.canceled",
    }.get(STATUSES.get(status), "ignored")
    operation = payload.get("MerchRefundId")
    if status in {"PARTIAL_REFUNDED", "REFUNDED"}:
        kind = "refund.succeeded"
    # Не сохраняем Token, PAN и прочие карточные данные в журнале.
    safe = {"Status": status, "Amount": cents, "OrderId": local_id, "PaymentId": remote_id}
    if isinstance(operation, str) and re.fullmatch("[0-9a-f]{32}", operation):
        safe["MerchRefundId"] = operation
    digest = hashlib.sha256(json.dumps(safe, sort_keys=True).encode()).hexdigest()
    return dict(provider_event_id=f"tbank:{digest}", event_type=kind,
                provider_payment_id=provider_prefix() + remote_id, payment_id=int(local_id), status=status, payload=safe)


async def reset_failed_order(order, payment, session, history, *, changed_by=None):
    if order.status == "cancelled":
        return
    order.sync_status = "pending"
    if order.status not in {"new", "confirmed", "awaiting_confirmation", "assembling"}:
        return
    previous = order.status
    order.status = "pending_payment"
    result = "отменён" if payment.status == "cancelled" else "отклонён"
    await history.create(
        session=session, order_id=order.id, old_status=previous, status=order.status,
        comment=f"Платёж №{payment.id} {result}. Заказ ожидает оплаты.", changed_by=changed_by,
    )


async def open_reserved_order(order, session, history):
    if order.status != "pending_payment" or order.payment_method == "sbp" or settings.payments.tbank_capture_mode != "manual":
        return
    order.status = "new"
    order.sync_status = "pending"
    await history.create(
        session=session, order_id=order.id, old_status="pending_payment", status="new",
        comment="Т-Банк зарезервировал средства до сборки заказа", changed_by=None,
    )
