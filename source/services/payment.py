from dataclasses import dataclass
from decimal import Decimal
from datetime import datetime
import hashlib
import hmac
import json
import urllib.parse
import urllib.request
import asyncio
import base64
from uuid import uuid5, NAMESPACE_URL
from source.repositories.settings import SettingsRepository
from source.services.notification_cache import NotificationCacheService
from source.services.one_c import OneCIntegrationService
from source.services import tbank
from source.config.logging import logger
from source.services.notifications import (
    customer_notification_enabled, order_notice, push_payment_update, record_payment_update,
)

from source.config.settings import settings
from source.utils.order import RESERVED_PAYMENT_STATUSES, can_cancel_order_payment, can_confirm_order_payment
from source.utils.validation import validate_no_null_characters
from source.db.models.choises.enum import UserRole
from source.errors.auth import (
    InactiveUserError,
    PaymentAlreadyPaidError,
    PaymentAlreadyConfirmedError,
    PaymentAccessDeniedError,
    PaymentCancellationStatusNotAllowedError,
    PaymentConfirmationNotSupportedError,
    PaymentConfirmationStatusNotAllowedError,
    PaymentConfirmationAmountMismatchError,
    PaymentNotFoundError,
    PaymentProviderConfirmError,
    PaymentProviderCancelError,
    PaymentProviderRefundError,
    PaymentProviderCreateError,
    PaymentNotPaidError,
    InvalidRefundAmountError,
    RefundAmountExceedsAvailableError,
    InvalidPaymentWebhookPayloadError,
)
from source.schemas.pydantic.payment import (
    PaymentCancelPaymentResponse,
    PaymentCancelResponse,
    PaymentConfirmResponse,
    PaymentCreateResponse,
    PaymentDetailResponse,
    PaymentRefundResponse,
    RefundResponse,
)


@dataclass(slots=True)
class ProviderPayment:
    provider_payment_id: str
    payment_url: str | None
    status: str
    paid_at: datetime | None = None


@dataclass(slots=True)
class ProviderPaymentStatus:
    status: str
    paid_at: object | None = None


@dataclass(slots=True)
class ProviderWebhookEvent:
    provider_event_id: str
    event_type: str
    provider_payment_id: str | None
    payment_id: int | None
    status: str | None
    payload: dict


@dataclass(slots=True)
class ProviderRefund:
    provider_refund_id: str
    status: str


class PaymentProviderService:
    def parse_robokassa_params(self, raw_body: bytes) -> dict[str, str]:
        try:
            params = urllib.parse.parse_qs(
                raw_body.decode("utf-8"), keep_blank_values=True,
                strict_parsing=True, max_num_fields=64, errors="strict",
            )
        except (UnicodeError, ValueError) as error:
            raise InvalidPaymentWebhookPayloadError from error
        if any(len(values) != 1 for values in params.values()):
            raise InvalidPaymentWebhookPayloadError
        result = {key: values[0] for key, values in params.items()}
        try:
            validate_no_null_characters(result)
        except ValueError as error:
            raise InvalidPaymentWebhookPayloadError from error
        if any(not result.get(key) for key in ("OutSum", "InvId", "SignatureValue")):
            raise InvalidPaymentWebhookPayloadError
        if not result["InvId"].isascii() or not result["InvId"].isdigit():
            raise InvalidPaymentWebhookPayloadError
        if len(result["InvId"]) > 19 or not 0 < int(result["InvId"]) <= 9223372036854775807:
            raise InvalidPaymentWebhookPayloadError
        if any(":" in value for key, value in result.items() if key.startswith("Shp_")):
            raise InvalidPaymentWebhookPayloadError
        if any(":" in key or "=" in key for key in result if key.startswith("Shp_")):
            raise InvalidPaymentWebhookPayloadError
        return result

    async def request_yookassa(
        self,
        *,
        method,
        path,
        data=None,
        session=None,
        shop_id=None,
        secret_key=None,
        operation_key=None,
    ):
        if session is not None:
            configured = await SettingsRepository().get(session=session)
            if configured:
                shop_id = shop_id or configured.yookassa_shop_id
                secret_key = secret_key or configured.yookassa_secret_key
        shop_id = shop_id or settings.payments.provider_shop_id
        secret_key = secret_key or settings.payments.provider_secret_key
        if not shop_id or not secret_key:
            raise PaymentProviderCreateError

        def send():
            headers = {
                "Content-Type": "application/json",
                "Authorization": "Basic "
                + base64.b64encode(f"{shop_id}:{secret_key}".encode()).decode(),
            }
            if method != "GET":
                headers["Idempotence-Key"] = str(
                    uuid5(
                        NAMESPACE_URL,
                        operation_key or path + json.dumps(data, sort_keys=True),
                    )
                )
            request = urllib.request.Request(
                "https://api.yookassa.ru/v3/" + path,
                data=json.dumps(data).encode() if data is not None else None,
                headers=headers,
                method=method,
            )
            with urllib.request.urlopen(request, timeout=15) as response:
                result = json.load(response)
            if not isinstance(result, dict):
                raise PaymentProviderCreateError
            return result

        try:
            return await asyncio.to_thread(send)
        except Exception as error:
            raise PaymentProviderCreateError from error

    def payment_status(self, data):
        status = {"succeeded": "paid", "canceled": "cancelled"}.get(
            data["status"], data["status"]
        )
        paid_at = (
            datetime.fromisoformat(data["captured_at"].replace("Z", "+00:00"))
            if data.get("captured_at")
            else None
        )
        return ProviderPaymentStatus(status=status, paid_at=paid_at)

    async def create_payment(
        self,
        *,
        amount: Decimal,
        currency: str,
        order_number: str,
        description: str,
        return_url: str,
        webhook_url: str,
        customer_email: str | None = None,
        provider: str | None = None,
        robokassa_login: str | None = None,
        robokassa_password_1: str | None = None,
        robokassa_is_test: bool = False,
        yookassa_shop_id: str | None = None,
        yookassa_secret_key: str | None = None,
        payment_id: int | None = None,
        sbp: bool = False,
    ) -> ProviderPayment:
        selected_provider = (
            provider or settings.payments.provider or "yookassa"
        ).lower()
        if selected_provider == "tbank":
            remote_id, url = await tbank.initiate(
                payment_id=payment_id, amount=amount, currency=currency, description=description,
                return_url=return_url, webhook_url=webhook_url, sbp=sbp,
            )
            return ProviderPayment(provider_payment_id=remote_id, payment_url=url, status="pending")
        if selected_provider not in ("yookassa", "robokassa"):
            raise PaymentProviderCreateError

        if selected_provider == "robokassa":
            merchant_login = (
                robokassa_login or settings.payments.robokassa_merchant_login
            )
            password_1 = robokassa_password_1 or settings.payments.robokassa_password_1
            if not merchant_login or not password_1:
                raise PaymentProviderCreateError

            out_sum = f"{amount:.2f}"
            inv_id = (
                payment_id
                if payment_id is not None
                else int(order_number) if str(order_number).isdigit() else 0
            )

            shp_params: dict[str, str] = {"Shp_order_number": str(order_number)}
            if payment_id is not None:
                shp_params["Shp_payment_id"] = str(payment_id)

            sorted_shp = sorted(shp_params.items(), key=lambda x: x[0])
            shp_signature_part = ":".join(f"{k}={v}" for k, v in sorted_shp)
            signature_source = f"{merchant_login}:{out_sum}:{inv_id}:{password_1}"
            if shp_signature_part:
                signature_source = f"{signature_source}:{shp_signature_part}"
            signature_value = hashlib.new(settings.payments.robokassa_hash_algorithm, signature_source.encode("utf-8")).hexdigest()

            query_params: dict[str, str] = {
                "MerchantLogin": merchant_login,
                "OutSum": out_sum,
                "InvId": str(inv_id),
                "Description": description,
                "SignatureValue": signature_value,
            }
            if robokassa_is_test or settings.payments.robokassa_is_test:
                query_params["IsTest"] = "1"
            if customer_email:
                query_params["Email"] = customer_email
            for k, v in sorted_shp:
                query_params[k] = v

            payment_url = f"https://auth.robokassa.ru/Merchant/Index.aspx?{urllib.parse.urlencode(query_params)}"
            return ProviderPayment(
                provider_payment_id=f"robokassa-{inv_id}" if payment_id is not None else f"robokassa-{order_number}",
                payment_url=payment_url,
                status="pending",
            )

        data = await self.request_yookassa(
            method="POST",
            path="payments",
            shop_id=yookassa_shop_id,
            secret_key=yookassa_secret_key,
            operation_key=f"payment:{order_number}:{payment_id}",
            data={
                "amount": {"value": f"{amount:.2f}", "currency": currency},
                "capture": settings.payments.capture_mode != "manual",
                "confirmation": {"type": "redirect", "return_url": return_url},
                "description": description[:128],
                "metadata": {
                    "payment_id": str(payment_id),
                    "order_number": order_number,
                },
            },
        )
        return ProviderPayment(
            provider_payment_id=data["id"],
            payment_url=data.get("confirmation", {}).get("confirmation_url"),
            status=self.payment_status(data).status,
            paid_at=self.payment_status(data).paid_at,
        )

    async def get_payment_status(
        self, *, provider_payment_id: str, session=None
    ) -> ProviderPaymentStatus:
        if not provider_payment_id or provider_payment_id.startswith("robokassa-"):
            raise PaymentProviderConfirmError
        data = await self.request_yookassa(
            method="GET",
            path="payments/" + urllib.parse.quote(provider_payment_id, safe=""),
            session=session,
        )
        return self.payment_status(data)

    async def confirm_payment(
        self,
        *,
        provider_payment_id: str,
        amount: Decimal | None = None,
        session=None,
        currency=None,
    ) -> ProviderPaymentStatus:
        if settings.payments.capture_mode != "manual":
            raise PaymentConfirmationNotSupportedError
        if not provider_payment_id or provider_payment_id.startswith("robokassa-"):
            raise PaymentProviderConfirmError
        try:
            data = await self.request_yookassa(
                method="POST",
                path=f"payments/{urllib.parse.quote(provider_payment_id, safe='')}/capture",
                session=session,
                data=(
                    {
                        "amount": {
                            "value": f"{amount:.2f}",
                            "currency": currency or settings.payments.currency,
                        }
                    }
                    if amount is not None
                    else {}
                ),
            )
            return self.payment_status(data)
        except PaymentProviderCreateError as error:
            raise PaymentProviderConfirmError from error

    async def cancel_payment(
        self, *, provider_payment_id: str, reason: str | None = None, session=None
    ) -> ProviderPaymentStatus:
        if not provider_payment_id or provider_payment_id.startswith("robokassa-"):
            raise PaymentProviderCancelError
        try:
            data = await self.request_yookassa(
                method="POST",
                path=f"payments/{urllib.parse.quote(provider_payment_id, safe='')}/cancel",
                data={},
                session=session,
            )
            return self.payment_status(data)
        except PaymentProviderCreateError as error:
            raise PaymentProviderCancelError from error

    async def refund_payment(
        self,
        *,
        provider_payment_id: str,
        amount: Decimal,
        reason: str | None = None,
        session=None,
        currency=None,
        operation_key=None,
    ) -> ProviderRefund:
        if not provider_payment_id or provider_payment_id.startswith("robokassa-"):
            raise PaymentProviderRefundError
        try:
            data = await self.request_yookassa(
                method="POST",
                path="refunds",
                session=session,
                operation_key=operation_key,
                data={
                    "payment_id": provider_payment_id,
                    "amount": {
                        "value": f"{amount:.2f}",
                        "currency": currency or settings.payments.currency,
                    },
                    "description": (reason or "Возврат заказа")[:250],
                },
            )
            return ProviderRefund(provider_refund_id=data["id"], status=data["status"])
        except PaymentProviderCreateError as error:
            raise PaymentProviderRefundError from error

    def verify_webhook_signature(
        self,
        *,
        raw_body: bytes,
        signature: str | None,
        robokassa_password_2: str | None = None,
    ) -> bool:
        try:
            raw_str = raw_body.decode("utf-8")
        except UnicodeDecodeError:
            raw_str = ""

        # Robokassa ResultURL signature check
        if not raw_str.lstrip().startswith("{"):
            try:
                params = self.parse_robokassa_params(raw_body)
            except InvalidPaymentWebhookPayloadError:
                return False
            out_sum = params["OutSum"]
            inv_id = params["InvId"]
            sig_received = params["SignatureValue"]
            pwd2 = robokassa_password_2 or settings.payments.robokassa_password_2
            if not pwd2 or not sig_received:
                return False

            shp_params = {k: v for k, v in params.items() if k.startswith("Shp_")}
            sorted_shp = sorted(shp_params.items(), key=lambda x: x[0])
            shp_part = ":".join(f"{k}={v}" for k, v in sorted_shp)
            sign_str = f"{out_sum}:{inv_id}:{pwd2}"
            if shp_part:
                sign_str = f"{sign_str}:{shp_part}"
            expected_sig = hashlib.new(settings.payments.robokassa_hash_algorithm, sign_str.encode("utf-8")).hexdigest()
            return hmac.compare_digest(expected_sig, sig_received.lower()) if sig_received.isascii() else False

        # YooKassa signature check
        if not signature or not settings.payments.provider_webhook_secret:
            return False
        expected_signature = hmac.new(
            settings.payments.provider_webhook_secret.encode("utf-8"),
            raw_body,
            hashlib.sha256,
        ).hexdigest()
        return hmac.compare_digest(signature, expected_signature) if signature.isascii() else False

    def parse_webhook_event(self, *, raw_body: bytes) -> ProviderWebhookEvent:
        try:
            raw_str = raw_body.decode("utf-8")
        except UnicodeDecodeError as error:
            raise InvalidPaymentWebhookPayloadError from error

        # Robokassa ResultURL format
        if not raw_str.lstrip().startswith("{"):
            params = self.parse_robokassa_params(raw_body)
            inv_id = params["InvId"]
            out_sum = params["OutSum"]
            shp_payment_id = params.get("Shp_payment_id")

            if not out_sum or not inv_id:
                raise InvalidPaymentWebhookPayloadError

            parsed_payment_id = None
            if shp_payment_id is not None:
                try:
                    parsed_payment_id = int(shp_payment_id)
                except (ValueError, TypeError) as error:
                    raise InvalidPaymentWebhookPayloadError from error
                if parsed_payment_id <= 0 or str(parsed_payment_id) != inv_id:
                    raise InvalidPaymentWebhookPayloadError

            provider_payment_id = f"robokassa-{inv_id}"
            event_id = f"robokassa:payment.succeeded:{inv_id}"

            return ProviderWebhookEvent(
                provider_event_id=str(event_id),
                event_type="payment.succeeded",
                provider_payment_id=provider_payment_id,
                payment_id=parsed_payment_id or int(inv_id),
                status="succeeded",
                payload={key: value for key, value in params.items() if key in {"InvId", "OutSum"} or key.startswith("Shp_")},
            )

        # YooKassa JSON format
        def unique_object(pairs):
            result = {}
            for key, value in pairs:
                if key in result:
                    raise InvalidPaymentWebhookPayloadError
                result[key] = value
            return result

        try:
            payload = json.loads(raw_str, object_pairs_hook=unique_object)
            validate_no_null_characters(payload)
        except (ValueError, RecursionError) as error:
            raise InvalidPaymentWebhookPayloadError from error

        if not isinstance(payload, dict):
            raise InvalidPaymentWebhookPayloadError
        if "TerminalKey" in payload:
            return ProviderWebhookEvent(**tbank.notification(payload))
        event_type = payload.get("event")
        event_object = payload.get("object")
        if not isinstance(event_type, str) or not event_type or len(event_type) > 100 or not isinstance(event_object, dict):
            raise InvalidPaymentWebhookPayloadError

        provider_payment_id = event_object.get("id")
        metadata = event_object.get("metadata", {})
        if metadata is None:
            metadata = {}
        if not isinstance(metadata, dict) or not isinstance(provider_payment_id, str) or not provider_payment_id or len(provider_payment_id) > 128:
            raise InvalidPaymentWebhookPayloadError
        payment_id = metadata.get("payment_id")
        try:
            parsed_payment_id = int(payment_id) if payment_id is not None else None
        except (TypeError, ValueError) as error:
            raise InvalidPaymentWebhookPayloadError from error

        if event_type.startswith("refund.") and not isinstance(event_object.get("payment_id"), str):
            raise InvalidPaymentWebhookPayloadError
        provider_event_id = f"yookassa:{event_type}:{provider_payment_id}"

        return ProviderWebhookEvent(
            provider_event_id=str(provider_event_id),
            event_type=event_type,
            provider_payment_id=str(
                event_object.get("payment_id")
                if event_type.startswith("refund.")
                else provider_payment_id
            ),
            payment_id=parsed_payment_id,
            status=event_object.get("status"),
            payload=payload,
        )


class PaymentService:
    async def _dispatch_payment_success(self, *, session, commiter, order, notification_service,
        email_service, telegram_service, web_push_service, push_subscription_repository, notice) -> None:
        if notification_service is None:
            return
        try:
            await notification_service.notify_payment_success(
                session=session, order=order, email_service=email_service, telegram_service=telegram_service,
                web_push_service=web_push_service, push_subscription_repository=push_subscription_repository,
                notice=notice,
            )
            await commiter.commit()
        except Exception as error:
            await commiter.rollback()
            logger.warning("Failed to dispatch payment notification: %s", type(error).__name__)

    async def create_payment(
        self,
        *,
        payment_repository,
        session,
        order,
        commiter=None,
        redis_service=None,
        user=None,
        order_repository=None,
        order_service=None,
        payment_provider_service: PaymentProviderService | None = None,
        order_cache_service=None,
        settings_repository=None,
        order_status_history_repository=None,
        notification_repository=None,
        notification_service=None,
        email_service=None,
        telegram_service=None,
        web_push_service=None,
        push_subscription_repository=None,
    ):
        provider = settings.payments.provider
        robokassa_login = getattr(settings.payments, "robokassa_merchant_login", None)
        robokassa_pwd1 = getattr(settings.payments, "robokassa_password_1", None)
        robokassa_is_test = getattr(settings.payments, "robokassa_is_test", False)
        yookassa_shop_id = getattr(settings.payments, "provider_shop_id", None)
        yookassa_secret_key = getattr(settings.payments, "provider_secret_key", None)

        if settings_repository is not None and session is not None:
            store_settings, _ = await settings_repository.get_or_create_default(
                session=session
            )
            if store_settings is not None:
                if getattr(store_settings, "payment_provider", None):
                    provider = store_settings.payment_provider
                if getattr(store_settings, "robokassa_merchant_login", None):
                    robokassa_login = store_settings.robokassa_merchant_login
                if getattr(store_settings, "robokassa_password_1", None):
                    robokassa_pwd1 = store_settings.robokassa_password_1
                if hasattr(store_settings, "robokassa_is_test"):
                    robokassa_is_test = bool(store_settings.robokassa_is_test)
                if getattr(store_settings, "yookassa_shop_id", None):
                    yookassa_shop_id = store_settings.yookassa_shop_id
                if getattr(store_settings, "yookassa_secret_key", None):
                    yookassa_secret_key = store_settings.yookassa_secret_key

        if provider == "tbank" and not tbank.available_for_store(getattr(order, "fulfilling_store_id", None)):
            raise PaymentProviderCreateError
        if commiter is None:
            await payment_repository.create(
                session=session,
                order_id=order.id,
                amount=order.final_price,
                currency=settings.payments.currency,
                status="unpaid",
                provider=provider,
                payment_url=None,
            )
            return None

        active_payment = None
        try:
            await session.refresh(order, with_for_update=True)
            order_service.validate_order_for_payment(order=order, user=user)
            active_payment = await payment_repository.get_active_by_order_id(
                session=session, order_id=order.id
            )
            if (
                active_payment is not None
                and active_payment.provider_payment_id
                and (active_payment.payment_url or active_payment.status in {"waiting_for_capture", "authorized"})
            ):
                if active_payment.provider == "tbank" and (
                    provider != "tbank" or not active_payment.provider_payment_id.startswith(tbank.provider_prefix())
                    or active_payment.amount != order.final_price
                ):
                    raise PaymentProviderCreateError
                return self._build_response(order=order, payment=active_payment)
            payment = active_payment or await payment_repository.create(
                session=session,
                order_id=order.id,
                amount=order.final_price,
                currency=settings.payments.currency,
                status="pending",
                provider=provider,
                payment_url=None,
            )
            if provider == "tbank":
                payment.amount = order.final_price
                payment.currency = settings.payments.currency
            provider_payment = await payment_provider_service.create_payment(
                **({"sbp": order.payment_method == "sbp"} if provider == "tbank" else {}),
                amount=order.final_price,
                currency=settings.payments.currency,
                order_number=order.order_number,
                description=f"Оплата заказа {order.order_number}",
                return_url=settings.payments.return_url,
                webhook_url=settings.payments.webhook_url,
                customer_email=order.customer_email,
                provider=provider,
                robokassa_login=robokassa_login,
                robokassa_password_1=robokassa_pwd1,
                robokassa_is_test=robokassa_is_test,
                yookassa_shop_id=yookassa_shop_id,
                yookassa_secret_key=yookassa_secret_key,
                payment_id=payment.id,
            )
            # An unpaid placeholder may predate a change of provider in the admin panel.
            payment.provider = provider
            payment = await payment_repository.update_provider_data(
                session=session,
                payment=payment,
                provider_payment_id=provider_payment.provider_payment_id,
                payment_url=provider_payment.payment_url,
                status=provider_payment.status,
            )
            if order.payment_status != provider_payment.status:
                await order_repository.update_payment_status(
                    session=session,
                    order=order,
                    payment_status=provider_payment.status,
                )
            notice = None
            if provider_payment.status == "paid":
                payment.paid_at = getattr(provider_payment, "paid_at", None)
                if order.status == "pending_payment":
                    await order_repository.update_status(session=session, order=order, status="new")
                    await order_status_history_repository.create(
                        session=session, order_id=order.id, old_status="pending_payment", status="new",
                        comment="Оплата подтверждена платёжным провайдером", changed_by=None,
                    )
                await OneCIntegrationService().mark_order_pending_sync(order=order)
                if notification_repository is not None and await customer_notification_enabled(session=session, event="payment"):
                    title, message = order_notice(order, "paid")
                    notice = await notification_repository.create(
                        session=session, user_id=order.user_id, order_id=getattr(order, "id", None), type="payment",
                        title=title, message=message,
                    )
            await commiter.commit()
        except Exception as error:
            await commiter.rollback()
            if isinstance(error, PaymentProviderCreateError):
                raise
            raise

        await order_cache_service.invalidate_order(
            redis_service=redis_service,
            user_id=user.id,
            order_id=order.id,
        )
        if provider_payment.status == "paid":
            await self._dispatch_payment_success(
                notice=notice,
                session=session, commiter=commiter, order=order, notification_service=notification_service,
                email_service=email_service, telegram_service=telegram_service, web_push_service=web_push_service,
                push_subscription_repository=push_subscription_repository,
            )
        return self._build_response(order=order, payment=payment)

    async def _refund(self, *, provider, payment, already_refunded, **kwargs):
        if getattr(payment, "provider", None) == "tbank":
            try:
                remote_id = await tbank.refund(payment, kwargs["amount"], already_refunded)
                return ProviderRefund(provider_refund_id=remote_id, status="succeeded")
            except PaymentProviderCreateError as error:
                raise PaymentProviderRefundError from error
        return await provider.refund_payment(provider_payment_id=payment.provider_payment_id, **kwargs)

    async def create_refund_request(self, *, order, session, payment) -> None:
        from source.repositories.refund import RefundRepository

        refunded = await RefundRepository().sum_refunded_by_payment_id(
            session=session, payment_id=payment.id
        )
        amount = payment.amount - refunded
        if amount <= 0:
            return
        result = await self._refund(
            provider=PaymentProviderService(), payment=payment, already_refunded=refunded,
            amount=amount,
            currency=payment.currency,
            session=session,
            reason="Отмена заказа",
            operation_key=f"refund:{payment.id}:{refunded}:{amount}",
        )
        await RefundRepository().create(
            session=session,
            payment_id=payment.id,
            amount=amount,
            currency=payment.currency,
            status=result.status,
            reason="Отмена заказа",
            provider_refund_id=result.provider_refund_id,
        )
        succeeded_amount = await RefundRepository().sum_succeeded_by_payment_id(session=session, payment_id=payment.id)
        payment.refund_status = (
            ("refunded" if succeeded_amount >= payment.amount else "partial_refunded")
            if result.status == "succeeded" else "pending"
        )
        if result.status == "succeeded":
            order.payment_status = payment.refund_status
        await session.flush()

    def build_fiscal_receipt_items(self, *, order, order_items) -> list[dict]:
        items = []
        for item in order_items:
            items.append(
                {
                    "name": item.product_name,
                    "quantity": item.quantity,
                    "price": item.price,
                    "total_amount": item.final_price,
                    "payment_subject": 1,
                    "payment_subject_name": "ТОВАР",
                }
            )
        if getattr(order, "delivery_price", Decimal("0")) > Decimal("0"):
            items.append(
                {
                    "name": "Услуга курьерской доставки",
                    "quantity": Decimal("1.0"),
                    "price": order.delivery_price,
                    "total_amount": order.delivery_price,
                    "payment_subject": 4,
                    "payment_subject_name": "УСЛУГА",
                }
            )
        return items

    async def get_payment_detail(
        self,
        *,
        session,
        commiter,
        redis_service,
        user,
        payment_id: int,
        payment_repository,
        order_repository,
        order_status_history_repository,
        payment_provider_service: PaymentProviderService,
        payment_cache_service,
        order_cache_service,
        notification_service=None,
        email_service=None,
        telegram_service=None,
        notification_repository=None,
        web_push_service=None,
        push_subscription_repository=None,
    ) -> PaymentDetailResponse:
        if not user.is_active or user.is_deleted:
            raise InactiveUserError

        cached_payment = await payment_cache_service.get_detail(
            redis_service=redis_service,
            user_id=user.id,
            payment_id=payment_id,
        )
        if cached_payment is not None:
            return cached_payment

        payment = await payment_repository.get_by_id(
            session=session, payment_id=payment_id
        )
        if payment is None:
            raise PaymentNotFoundError
        order = await order_repository.get_by_id(
            session=session, order_id=payment.order_id
        )
        if order is None:
            raise PaymentNotFoundError
        if order.user_id != user.id:
            raise PaymentAccessDeniedError

        payment_settled = False
        notice = None
        update = None
        syncable_statuses = {"unpaid", "pending", "waiting_for_capture", "authorized"}
        if (
            (settings.payments.status_sync_enabled or payment.provider == "tbank")
            and payment.status in syncable_statuses
            and payment.provider_payment_id
            and payment.provider != "robokassa"
        ):
            if payment.provider == "tbank":
                data = await tbank.state(payment)
                current = tbank.STATUSES.get(data["Status"], payment.status)
                if current in {"paid", "waiting_for_capture"} and data.get("Amount") != tbank.kopecks(payment.amount):
                    raise PaymentProviderCreateError
                provider_status = ProviderPaymentStatus(
                    status=current, paid_at=datetime.now(settings.tz) if current == "paid" else None,
                )
            else:
                provider_status = await payment_provider_service.get_payment_status(
                    provider_payment_id=payment.provider_payment_id,
                    session=session,
                )
            await session.refresh(order, with_for_update=True)
            await session.refresh(payment, with_for_update=True)
            if payment.provider == "tbank":
                latest = await payment_repository.get_by_order_id(session=session, order_id=order.id)
                if latest is None or latest.id != payment.id or order.status == "cancelled":
                    raise PaymentProviderCreateError
            if provider_status.status != payment.status and payment.status in syncable_statuses:
                try:
                    payment = await payment_repository.update_status(
                        session=session,
                        payment=payment,
                        status=provider_status.status,
                        paid_at=provider_status.paid_at,
                        cancelled_at=datetime.now(settings.tz) if provider_status.status == "cancelled" else None,
                    )
                    await order_repository.update_payment_status(
                        session=session,
                        order=order,
                        payment_status="unpaid" if payment.provider == "tbank" and provider_status.status == "cancelled"
                        else provider_status.status,
                    )
                    if payment.provider == "tbank" and provider_status.status in {"failed", "cancelled"}:
                        await tbank.reset_failed_order(order, payment, session, order_status_history_repository)
                    if payment.provider == "tbank" and provider_status.status == "waiting_for_capture":
                        await tbank.open_reserved_order(order, session, order_status_history_repository)
                    if provider_status.status == "paid" and order.status == "pending_payment":
                        await order_repository.update_status(
                            session=session, order=order, status="new"
                        )
                        await order_status_history_repository.create(
                            session=session,
                            order_id=order.id,
                            old_status="pending_payment",
                            status="new",
                            comment="Оплата подтверждена платёжным провайдером",
                            changed_by=None,
                        )
                    if provider_status.status == "paid":
                        await OneCIntegrationService().mark_order_pending_sync(order=order)
                        if notification_repository is not None and await customer_notification_enabled(session=session, event="payment"):
                            title, message = order_notice(order, "paid")
                            notice = await notification_repository.create(
                                session=session, user_id=order.user_id, order_id=getattr(order, "id", None), type="payment",
                                title=title, message=message,
                            )
                        payment_settled = True
                    else:
                        update = await record_payment_update(
                            session=session, notification_repository=notification_repository, order=order, payment=payment,
                        )
                    await commiter.commit()
                except Exception:
                    await commiter.rollback()
                    raise
                await order_cache_service.invalidate_order(
                    redis_service=redis_service,
                    user_id=user.id,
                    order_id=order.id,
                )

        await push_payment_update(
            session=session, web_push_service=web_push_service,
            push_subscription_repository=push_subscription_repository, update=update,
        )
        if payment_settled:
            await self._dispatch_payment_success(
                notice=notice,
                session=session, commiter=commiter, order=order, notification_service=notification_service,
                email_service=email_service, telegram_service=telegram_service, web_push_service=web_push_service,
                push_subscription_repository=push_subscription_repository,
            )

        response = self._build_detail_response(order=order, payment=payment)
        if payment.provider == "tbank" and payment.status in syncable_statuses:
            return response
        await payment_cache_service.set_detail(
            redis_service=redis_service,
            user_id=user.id,
            payment_id=payment.id,
            response=response,
            ttl_seconds=settings.payments.detail_cache_ttl_seconds,
        )
        return response

    async def confirm_payment(
        self,
        *,
        session,
        commiter,
        redis_service,
        user,
        payment_id: int,
        amount: Decimal | None,
        payment_repository,
        order_repository,
        order_status_history_repository,
        payment_provider_service: PaymentProviderService,
        payment_cache_service,
        order_cache_service,
        notification_service=None,
        email_service=None,
        telegram_service=None,
        notification_repository=None,
        web_push_service=None,
        push_subscription_repository=None,
    ) -> PaymentConfirmResponse:
        if not user.is_active or user.is_deleted:
            raise InactiveUserError

        payment = await payment_repository.get_by_id(
            session=session, payment_id=payment_id
        )
        if payment is None:
            raise PaymentNotFoundError
        order = await order_repository.get_by_id(
            session=session, order_id=payment.order_id
        )
        if order is None:
            raise PaymentNotFoundError
        if order.user_id != user.id:
            raise PaymentAccessDeniedError
        await session.refresh(order, with_for_update=True)
        await session.refresh(payment, with_for_update=True)
        if payment.status == "paid":
            raise PaymentAlreadyConfirmedError
        if payment.status not in RESERVED_PAYMENT_STATUSES:
            raise PaymentConfirmationStatusNotAllowedError
        if settings.payments.capture_mode != "manual" or payment.provider != "yookassa":
            raise PaymentConfirmationNotSupportedError
        if payment.amount != order.final_price or (amount is not None and amount != payment.amount):
            raise PaymentConfirmationAmountMismatchError
        if not can_confirm_order_payment(
            order=order, payment=payment, capture_mode=settings.payments.capture_mode,
        ):
            raise PaymentConfirmationStatusNotAllowedError
        latest = await payment_repository.get_by_order_id(session=session, order_id=order.id)
        if latest is None or latest.id != payment.id:
            raise PaymentConfirmationStatusNotAllowedError

        try:
            provider_status = await payment_provider_service.confirm_payment(
                provider_payment_id=payment.provider_payment_id,
                session=session,
                amount=amount,
                currency=payment.currency,
            )
            normalized_status = (
                "paid"
                if provider_status.status in {"paid", "succeeded"}
                else provider_status.status
            )
            payment = await payment_repository.update_status(
                session=session,
                payment=payment,
                status=normalized_status,
                paid_at=provider_status.paid_at,
            )
            notice = None
            if normalized_status == "paid":
                await order_repository.update_payment_status(
                    session=session,
                    order=order,
                    payment_status="paid",
                )
                if order.status == "pending_payment":
                    await order_repository.update_status(
                        session=session,
                        order=order,
                        status="new",
                    )
                    await order_status_history_repository.create(
                        session=session,
                        order_id=order.id,
                        old_status="pending_payment",
                        status="new",
                        comment="Оплата подтверждена платёжным провайдером",
                        changed_by=user.id,
                    )
                await OneCIntegrationService().mark_order_pending_sync(order=order)
                if notification_repository is not None and await customer_notification_enabled(session=session, event="payment"):
                    title, message = order_notice(order, "paid")
                    notice = await notification_repository.create(
                        session=session, user_id=order.user_id, order_id=getattr(order, "id", None), type="payment",
                        title=title, message=message,
                    )
            await commiter.commit()
        except (
            PaymentConfirmationNotSupportedError,
            PaymentProviderConfirmError,
        ):
            await commiter.rollback()
            raise
        except Exception:
            await commiter.rollback()
            raise

        await order_cache_service.invalidate_order(
            redis_service=redis_service,
            user_id=user.id,
            order_id=order.id,
        )
        await payment_cache_service.invalidate_detail(
            redis_service=redis_service,
            user_id=user.id,
            payment_id=payment.id,
        )
        if normalized_status == "paid":
            await self._dispatch_payment_success(
                notice=notice,
                session=session, commiter=commiter, order=order, notification_service=notification_service,
                email_service=email_service, telegram_service=telegram_service, web_push_service=web_push_service,
                push_subscription_repository=push_subscription_repository,
            )
        return PaymentConfirmResponse(
            id=payment.id,
            order_id=order.id,
            status=payment.status,
            amount=payment.amount,
            currency=payment.currency,
            paid_at=payment.paid_at,
        )

    async def cancel_payment(
        self,
        *,
        session,
        commiter,
        redis_service,
        user,
        payment_id: int,
        reason: str | None,
        payment_repository,
        order_repository,
        payment_provider_service: PaymentProviderService,
        payment_cache_service,
        order_cache_service,
        order_status_history_repository=None,
        notification_repository=None,
        web_push_service=None,
        push_subscription_repository=None,
    ) -> PaymentCancelResponse:
        if not user.is_active or user.is_deleted:
            raise InactiveUserError

        payment = await payment_repository.get_by_id(
            session=session, payment_id=payment_id
        )
        if payment is None:
            raise PaymentNotFoundError
        order = await order_repository.get_by_id(
            session=session, order_id=payment.order_id
        )
        if order is None:
            raise PaymentNotFoundError
        if order.user_id != user.id and getattr(user, "role", None) not in {UserRole.ADMIN, UserRole.MANAGER}:
            raise PaymentAccessDeniedError
        await session.refresh(order, with_for_update=True)
        await session.refresh(payment, with_for_update=True)
        if getattr(user, "assigned_pickup_point_id", None) not in (None, getattr(order, "fulfilling_store_id", None)):
            raise PaymentAccessDeniedError
        if payment.status == "paid":
            raise PaymentAlreadyPaidError
        if not can_cancel_order_payment(order=order, payment=payment):
            raise PaymentCancellationStatusNotAllowedError
        latest = await payment_repository.get_by_order_id(session=session, order_id=order.id)
        if latest is None or latest.id != payment.id:
            raise PaymentCancellationStatusNotAllowedError

        try:
            if payment.provider == "tbank":
                try:
                    await tbank.cancel(payment)
                except PaymentProviderCreateError as error:
                    raise PaymentProviderCancelError from error
                provider_status = ProviderPaymentStatus(status="cancelled")
            else:
                provider_status = await payment_provider_service.cancel_payment(
                    provider_payment_id=payment.provider_payment_id,
                    session=session,
                    reason=reason,
                )
                if provider_status.status != "cancelled":
                    raise PaymentProviderCancelError
            payment = await payment_repository.update_status(
                session=session,
                payment=payment,
                status=provider_status.status,
                cancelled_at=datetime.now(settings.tz),
            )
            if payment.provider == "tbank":
                await tbank.reset_failed_order(
                    order, payment, session, order_status_history_repository, changed_by=user.id,
                )
            await order_repository.update_payment_status(
                session=session,
                order=order,
                payment_status="unpaid",
            )
            update = await record_payment_update(
                session=session, notification_repository=notification_repository, order=order, payment=payment,
            )
            await commiter.commit()
        except PaymentProviderCancelError:
            await commiter.rollback()
            raise
        except Exception:
            await commiter.rollback()
            raise

        await order_cache_service.invalidate_order(
            redis_service=redis_service,
            user_id=order.user_id,
            order_id=order.id,
        )
        await payment_cache_service.invalidate_detail(
            redis_service=redis_service,
            user_id=order.user_id,
            payment_id=payment.id,
        )
        await push_payment_update(
            session=session, web_push_service=web_push_service,
            push_subscription_repository=push_subscription_repository, update=update,
        )
        return PaymentCancelResponse(
            message="Платёж отменён",
            payment=PaymentCancelPaymentResponse(
                id=payment.id,
                order_id=order.id,
                status=payment.status,
                amount=payment.amount,
                currency=payment.currency,
                cancelled_at=payment.cancelled_at,
            ),
        )

    async def refund_payment(
        self,
        *,
        session,
        commiter,
        redis_service,
        user,
        payment_id: int,
        amount: Decimal | None,
        expected_available: Decimal | None = None,
        reason: str | None,
        payment_repository,
        refund_repository,
        order_repository,
        payment_provider_service: PaymentProviderService,
        payment_cache_service,
        order_cache_service,
        notification_service,
        email_service,
        telegram_service,
        notification_repository=None,
        web_push_service=None,
        push_subscription_repository=None,
    ) -> PaymentRefundResponse:
        payment = await payment_repository.get_by_id(
            session=session, payment_id=payment_id
        )
        if payment is None:
            raise PaymentNotFoundError
        order = await order_repository.get_by_id(
            session=session, order_id=payment.order_id
        )
        if order is None:
            raise PaymentNotFoundError

        await session.refresh(order, with_for_update=True)
        await session.refresh(payment, with_for_update=True)
        if getattr(user, "assigned_pickup_point_id", None) not in (None, getattr(order, "fulfilling_store_id", None)):
            raise PaymentAccessDeniedError
        if payment.status != "paid":
            raise PaymentNotPaidError

        already_refunded = await refund_repository.sum_refunded_by_payment_id(
            session=session,
            payment_id=payment.id,
        )
        available_amount = payment.amount - already_refunded
        if (expected_available is not None or getattr(payment, "provider", None) == "tbank") and expected_available != available_amount:
            raise RefundAmountExceedsAvailableError
        refund_amount = available_amount if amount is None else amount
        if refund_amount <= 0:
            raise InvalidRefundAmountError
        if refund_amount > available_amount:
            raise RefundAmountExceedsAvailableError

        try:
            provider_refund = await self._refund(
                provider=payment_provider_service, payment=payment, already_refunded=already_refunded,
                session=session,
                amount=refund_amount,
                currency=payment.currency,
                operation_key=f"refund:{payment.id}:{already_refunded}:{refund_amount}",
                reason=reason,
            )
            refund = await refund_repository.create(
                session=session,
                payment_id=payment.id,
                amount=refund_amount,
                currency=payment.currency,
                status=provider_refund.status,
                reason=reason,
                provider_refund_id=provider_refund.provider_refund_id,
            )
            succeeded_amount = await refund_repository.sum_succeeded_by_payment_id(
                session=session, payment_id=payment.id,
            )
            is_full_refund = succeeded_amount >= payment.amount
            refund_status = (
                ("refunded" if is_full_refund else "partial_refunded")
                if provider_refund.status == "succeeded"
                else "pending"
            )
            await payment_repository.update_refund_status(
                session=session,
                payment=payment,
                refund_status=refund_status,
            )
            if provider_refund.status == "succeeded":
                await order_repository.update_payment_status(
                    session=session,
                    order=order,
                    payment_status=refund_status,
                )
                if getattr(payment, "provider", None) == "tbank" and order.status != "cancelled":
                    await OneCIntegrationService().mark_order_pending_sync(order=order)
            await commiter.commit()
        except PaymentProviderRefundError:
            await commiter.rollback()
            raise
        except Exception:
            await commiter.rollback()
            raise

        await payment_cache_service.invalidate_detail(
            redis_service=redis_service,
            user_id=order.user_id,
            payment_id=payment.id,
        )
        await order_cache_service.invalidate_order(
            redis_service=redis_service,
            user_id=order.user_id,
            order_id=order.id,
        )
        await notification_service.notify_refund_created(
            refund_amount=refund_amount,
            refund_status=provider_refund.status,
            email_service=email_service,
            telegram_service=telegram_service,
            order=order,
            session=session,
            notification_repository=notification_repository,
            web_push_service=web_push_service,
            push_subscription_repository=push_subscription_repository,
        )
        if notification_repository is not None:
            await commiter.commit()
            await NotificationCacheService().invalidate_user(redis_service=redis_service, user_id=order.user_id)
        return PaymentRefundResponse(
            message="Возврат создан",
            refund=RefundResponse(
                id=refund.id,
                payment_id=payment.id,
                order_id=order.id,
                amount=refund.amount,
                currency=refund.currency,
                status=refund.status,
                reason=refund.reason,
                created_at=refund.created_date,
            ),
        )

    def _build_response(self, *, order, payment) -> PaymentCreateResponse:
        return PaymentCreateResponse(
            id=payment.id,
            order_id=order.id,
            order_number=order.order_number,
            amount=payment.amount,
            currency=payment.currency,
            status=payment.status,
            provider=payment.provider or settings.payments.provider,
            payment_url=tbank.pending_url(payment),
            created_at=payment.created_date,
        )

    def _build_detail_response(self, *, order, payment) -> PaymentDetailResponse:
        return PaymentDetailResponse(
            id=payment.id,
            order_id=order.id,
            order_number=order.order_number,
            amount=payment.amount,
            currency=payment.currency,
            status=payment.status,
            provider=payment.provider or settings.payments.provider,
            payment_url=tbank.pending_url(payment),
            paid_at=payment.paid_at,
            created_at=payment.created_date,
            updated_at=payment.updated_date,
        )
