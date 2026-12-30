from datetime import datetime
from decimal import Decimal, InvalidOperation
import hashlib
import json
import urllib.parse
from sqlalchemy import select, func
from source.db.models.refund import Refund
from sqlalchemy import text
from source.errors.auth import InvalidPaymentWebhookPayloadError
from source.config.settings import settings
from source.services import tbank
from source.repositories.refund import RefundRepository
from source.schemas.pydantic.payment import PaymentWebhookResponse
from source.services.notification_cache import NotificationCacheService
from source.services.notifications import (
    customer_notification_enabled, order_notice_url, push_payment_update, record_payment_update,
)


class PaymentWebhookService:
    async def process_webhook(
        self,
        *,
        raw_body: bytes,
        signature: str | None,
        session,
        commiter,
        redis_service,
        payment_provider_service,
        payment_repository,
        payment_webhook_log_repository,
        order_repository,
        order_status_history_repository,
        payment_cache_service,
        order_cache_service,
        profile_cache_service,
        notification_service,
        email_service,
        telegram_service,
        one_c_integration_service,
        settings_repository=None,
        notification_repository=None,
        web_push_service=None,
        push_subscription_repository=None,
        product_cache_service=None,
    ) -> PaymentWebhookResponse:
        if len(raw_body) > settings.payments.webhook_max_body_bytes:
            raise InvalidPaymentWebhookPayloadError
        robokassa_pwd_2 = getattr(settings.payments, "robokassa_password_2", None)
        if settings_repository is not None and session is not None:
            store_settings, _ = await settings_repository.get_or_create_default(
                session=session
            )
            if store_settings is not None and getattr(
                store_settings, "robokassa_password_2", None
            ):
                robokassa_pwd_2 = store_settings.robokassa_password_2

        event = payment_provider_service.parse_webhook_event(raw_body=raw_body)
        is_tbank = event.provider_event_id.startswith("tbank:")
        ack = PaymentWebhookResponse(message="OK" if is_tbank else "Webhook processed")
        if is_tbank:
            # Проверка подписи выполнена до удаления платёжных реквизитов из события.
            if event.event_type == "ignored":
                return ack
        elif "OutSum" in event.payload:
            if not payment_provider_service.verify_webhook_signature(
                raw_body=raw_body,
                signature=signature,
                robokassa_password_2=robokassa_pwd_2,
            ):
                from source.errors.auth import InvalidPaymentWebhookSignatureError

                raise InvalidPaymentWebhookSignatureError
        else:
            expected = {
                "payment.succeeded": "succeeded",
                "payment.canceled": "canceled",
                "payment.waiting_for_capture": "waiting_for_capture",
                "refund.succeeded": "succeeded",
            }
            if event.event_type not in expected:
                return PaymentWebhookResponse(message="Webhook ignored")
            object_id = event.payload["object"].get("id")
            if not isinstance(object_id, str) or not object_id:
                raise InvalidPaymentWebhookPayloadError
            kind = "refunds" if event.event_type.startswith("refund.") else "payments"
            verified = await payment_provider_service.request_yookassa(
                method="GET",
                path=kind + "/" + urllib.parse.quote(object_id, safe=""),
                session=session,
            )
            if verified.get("id") != object_id:
                raise InvalidPaymentWebhookPayloadError
            if (
                event.event_type not in expected
                or verified.get("status") != expected[event.event_type]
            ):
                return PaymentWebhookResponse(message="Webhook ignored")
            event = payment_provider_service.parse_webhook_event(
                raw_body=json.dumps(
                    {"event": event.event_type, "object": verified}
                ).encode(),
            )
        event_lock = int.from_bytes(
            hashlib.sha256(event.provider_event_id.encode()).digest()[:8],
            "big",
            signed=True,
        )
        await session.execute(
            text("SELECT pg_advisory_xact_lock(:key)"), {"key": event_lock}
        )
        if await payment_webhook_log_repository.exists_by_event_id(
            session=session,
            provider_event_id=event.provider_event_id,
        ):
            return ack

        payment = None
        if event.provider_payment_id is not None:
            payment = await payment_repository.get_by_provider_payment_id(
                session=session,
                provider_payment_id=event.provider_payment_id,
            )
        if payment is None and event.payment_id is not None:
            payment = await payment_repository.get_by_id(
                session=session, payment_id=event.payment_id
            )

        if payment is None:
            # The provider may notify before the payment transaction commits.
            raise RuntimeError("Payment not committed yet; retry webhook")

        is_robokassa = "OutSum" in event.payload
        expected_provider = "tbank" if is_tbank else ("robokassa" if is_robokassa else "yookassa")
        if payment.provider != expected_provider:
            raise InvalidPaymentWebhookPayloadError
        if event.payment_id is not None and event.payment_id != payment.id:
            raise InvalidPaymentWebhookPayloadError
        provider_id_matches = payment.provider_payment_id == event.provider_payment_id
        if is_robokassa and not provider_id_matches:
            # Старые ссылки использовали номер заказа вместо ID платежа.
            provider_id_matches = (
                str(payment.id) == event.payload["InvId"]
                and bool(event.payload.get("Shp_order_number"))
                and payment.provider_payment_id == f"robokassa-{event.payload['Shp_order_number']}"
            )
        if not provider_id_matches:
            raise InvalidPaymentWebhookPayloadError
        if not is_tbank and event.event_type.startswith("payment."):
            amount_data = event.payload.get("object", {}).get("amount", {})
            if not isinstance(amount_data, dict):
                raise InvalidPaymentWebhookPayloadError
            raw_amount = event.payload.get("OutSum", amount_data.get("value"))
            currency = amount_data.get(
                "currency", "RUB" if "OutSum" in event.payload else None
            )
            try:
                amount = Decimal(str(raw_amount))
            except (InvalidOperation, TypeError, ValueError) as error:
                raise InvalidPaymentWebhookPayloadError from error
            if (
                not amount.is_finite()
                or amount != payment.amount
                or currency != payment.currency
            ):
                raise InvalidPaymentWebhookPayloadError

        order = await order_repository.get_by_id(
            session=session, order_id=payment.order_id
        )
        if order is None:
            await payment_webhook_log_repository.create(
                session=session,
                provider_event_id=event.provider_event_id,
                event_type=event.event_type,
                provider_payment_id=event.provider_payment_id,
                payment_id=payment.id,
                payload=event.payload,
                processing_status="order_not_found",
                error_message="Order not found",
            )
            await commiter.commit()
            return ack

        await session.refresh(order, with_for_update=True)
        await session.refresh(payment, with_for_update=True)
        if is_robokassa and event.payload.get("Shp_order_number", order.order_number) != order.order_number:
            raise InvalidPaymentWebhookPayloadError

        if is_tbank:
            latest = await payment_repository.get_by_order_id(session=session, order_id=order.id)
            if latest is None or latest.id != payment.id:
                return ack
            if payment.currency != "RUB":
                raise InvalidPaymentWebhookPayloadError
            if event.status in {"CONFIRMED", "AUTHORIZED"} and payment.status != "paid":
                if event.payload["Amount"] != tbank.kopecks(payment.amount):
                    raise InvalidPaymentWebhookPayloadError
            if event.event_type == "refund.succeeded":
                if payment.status != "paid":
                    raise InvalidPaymentWebhookPayloadError
                # Остаток из GetState защищает от повторных и переставленных уведомлений.
                state = await tbank.state(payment)
                if state["Status"] not in {"REFUNDED", "PARTIAL_REFUNDED"} or type(state.get("Amount")) is not int:
                    raise InvalidPaymentWebhookPayloadError
                balance = state["Amount"]
                if not 0 <= balance < tbank.kopecks(payment.amount):
                    raise InvalidPaymentWebhookPayloadError
                refunded = await RefundRepository().sum_succeeded_by_payment_id(session=session, payment_id=payment.id)
                delta = payment.amount - Decimal(balance) / 100 - refunded
                if delta <= 0:
                    return ack
                event.payload["object"] = {
                    "id": f"{payment.provider_payment_id}:balance:{balance}",
                    "amount": {"currency": "RUB", "value": str(delta)},
                }

        ignore_event = (
            (is_tbank and payment.status in {"cancelled", "failed"})
            or (is_tbank and event.status == "AUTHORIZED" and payment.status == "waiting_for_capture")
            or
            (
                event.event_type in {"payment.failed", "payment.canceled"}
                and (
                    payment.status in {"paid", "cancelled", "failed"}
                    or order.payment_status in {"paid", "refunded", "partial_refunded"}
                )
            )
            or (event.event_type == "payment.succeeded" and payment.status == "paid")
            or (event.event_type == "payment.waiting_for_capture" and (
                payment.status in {"paid", "cancelled", "failed"}
                or order.payment_status in {"paid", "refunded", "partial_refunded"}
            ))
            or (
                event.event_type == "refund.succeeded"
                and payment.refund_status == "refunded"
            )
        )
        try:
            await payment_webhook_log_repository.create(
                session=session,
                provider_event_id=event.provider_event_id,
                event_type=event.event_type,
                provider_payment_id=event.provider_payment_id,
                payment_id=payment.id,
                payload=event.payload,
                processing_status="ignored" if ignore_event else "processed",
            )
            if ignore_event:
                await commiter.commit()
                return ack
            payment_succeeded = event.event_type == "payment.succeeded"
            if payment_succeeded:
                await payment_repository.update_status(
                    session=session,
                    payment=payment,
                    status="paid",
                    paid_at=payment.paid_at or datetime.now(settings.tz),
                )
                await order_repository.update_payment_status(
                    session=session, order=order, payment_status="paid"
                )
                if order.status == "pending_payment":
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
                await one_c_integration_service.mark_order_pending_sync(order=order)
            elif event.event_type == "payment.canceled":
                await payment_repository.update_status(
                    session=session, payment=payment, status="cancelled", cancelled_at=datetime.now(settings.tz),
                )
                await order_repository.update_payment_status(
                    session=session, order=order, payment_status="unpaid"
                )
            elif event.event_type == "payment.waiting_for_capture":
                await payment_repository.update_status(
                    session=session, payment=payment, status="waiting_for_capture"
                )
                await order_repository.update_payment_status(
                    session=session, order=order, payment_status="waiting_for_capture"
                )
                if is_tbank:
                    await tbank.open_reserved_order(order, session, order_status_history_repository)
            elif event.event_type == "payment.failed":
                await payment_repository.update_status(
                    session=session, payment=payment, status="failed"
                )
                await order_repository.update_payment_status(
                    session=session, order=order, payment_status="failed"
                )
            elif event.event_type == "refund.succeeded":
                refund_data = event.payload["object"]
                amount_data = refund_data.get("amount", {})
                try:
                    amount = Decimal(str(amount_data.get("value")))
                except (AttributeError, InvalidOperation, ValueError) as error:
                    raise InvalidPaymentWebhookPayloadError from error
                if (
                    not amount.is_finite()
                    or amount <= 0
                    or amount > payment.amount
                    or amount_data.get("currency") != payment.currency
                ):
                    raise InvalidPaymentWebhookPayloadError
                refund = await session.scalar(
                    select(Refund).where(Refund.provider_refund_id == refund_data["id"])
                )
                if refund is None:
                    refund = Refund(
                        payment_id=payment.id,
                        amount=amount,
                        currency=payment.currency,
                        status="succeeded",
                        provider_refund_id=refund_data["id"],
                    )
                    session.add(refund)
                elif refund.payment_id != payment.id or refund.amount != amount:
                    raise InvalidPaymentWebhookPayloadError
                elif refund.status == "succeeded":
                    # The operator already received the final state from the provider.
                    await commiter.commit()
                    return ack
                else:
                    refund.status = "succeeded"
                await session.flush()
                total = await session.scalar(
                    select(func.coalesce(func.sum(Refund.amount), 0)).where(
                        Refund.payment_id == payment.id, Refund.status == "succeeded"
                    )
                )
                payment.refund_status = (
                    "refunded" if total >= payment.amount else "partial_refunded"
                )
                await order_repository.update_payment_status(
                    session=session, order=order, payment_status=payment.refund_status
                )
            if is_tbank and order.status != "cancelled":
                if event.event_type in {"payment.canceled", "payment.failed"}:
                    await tbank.reset_failed_order(order, payment, session, order_status_history_repository)
                await one_c_integration_service.mark_order_pending_sync(order=order)
            update = None
            if event.event_type in {"payment.failed", "payment.canceled", "payment.waiting_for_capture"}:
                update = await record_payment_update(
                    session=session, notification_repository=notification_repository, order=order, payment=payment,
                )
            await commiter.commit()
        except Exception:
            await commiter.rollback()
            raise

        await payment_cache_service.invalidate_payment(
            redis_service=redis_service,
            user_id=order.user_id,
            payment_id=payment.id,
        )
        await order_cache_service.invalidate_order(
            redis_service=redis_service,
            user_id=order.user_id,
            order_id=order.id,
        )
        await profile_cache_service.delete_summary(
            redis_service=redis_service, user_id=order.user_id
        )
        if event.event_type == "payment.succeeded" and product_cache_service is not None:
            await product_cache_service.invalidate_popular(redis_service=redis_service)
        if event.event_type == "payment.succeeded":
            await notification_service.notify_payment_success(
                email_service=email_service,
                telegram_service=telegram_service,
                order=order,
                session=session,
                notification_repository=notification_repository,
                web_push_service=web_push_service,
                push_subscription_repository=push_subscription_repository,
            )
            await commiter.commit()
        elif (
            event.event_type == "refund.succeeded"
            and notification_repository is not None
            and await customer_notification_enabled(session=session, event="payment")
        ):
            title = f"Возврат по заказу {order.order_number} выполнен"
            value = f"{amount:.2f} ₽".replace(".", ",")
            message = f"Банк подтвердил возврат {value}."
            if total > amount:
                returned = f"{total:.2f} ₽".replace(".", ",")
                message += f" Всего по заказу возвращено {returned}."
            message += " Срок зачисления зависит от вашего банка."
            notice = await notification_repository.create(
                session=session, user_id=order.user_id, order_id=getattr(order, "id", None),
                type="payment", title=title, message=message,
            )
            await commiter.commit()
            update = {"user_id": order.user_id, "title": title, "body": message, "url": order_notice_url(order, notice)}
        await push_payment_update(
            session=session, web_push_service=web_push_service,
            push_subscription_repository=push_subscription_repository, update=update,
        )
        if notification_repository is not None:
            await NotificationCacheService().invalidate_user(redis_service=redis_service, user_id=order.user_id)
        return ack
