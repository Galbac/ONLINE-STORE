import asyncio
import json
import smtplib
import ssl
from decimal import Decimal
from email.message import EmailMessage
from email.utils import formataddr
from urllib.parse import urlencode
from urllib.request import Request, urlopen
from urllib.error import URLError
from typing import Literal

from source.config.logging import logger
from source.config.settings import settings
from source.errors.auth import InactiveUserError
from source.errors.notification import (
    NotificationAccessDeniedError,
    NotificationEmailDisabledError,
    NotificationNotFoundError,
    NotificationSendError,
    NotificationTelegramChatIdMissingError,
    NotificationTelegramDisabledError,
)
from source.schemas.pydantic.notifications import (
    MessageResponse,
    NotificationListResponse,
    NotificationQueryParams,
    NotificationResponse,
    TestEmailRequest,
    TestTelegramRequest,
)
from source.utils.query_hash import build_query_hash
from source.utils.order import get_order_status_label, get_payment_status_label
from source.repositories.delivery_time_slot import DeliveryTimeSlotRepository
from source.repositories.notification import NotificationSettingsRepository
from source.repositories.pickup_point import PickupPointRepository


def order_notice_url(order, notice) -> str:
    order_id = getattr(order, "id", None)
    if not order_id:
        return "/profile/orders"
    path = f"/profile/orders/{order_id}"
    notice_id = getattr(notice, "id", None)
    return f"{path}?notice={notice_id}" if isinstance(notice_id, int) and notice_id > 0 else path


async def record_payment_update(*, session, notification_repository, order, payment) -> dict | None:
    """Записываем результат под блокировкой платежа. Web Push отправляем после commit."""
    if notification_repository is None or payment.status not in {"failed", "cancelled", "waiting_for_capture"}:
        return None
    reserved = payment.status == "waiting_for_capture"
    if reserved and (
        payment.provider != "tbank" or settings.payments.tbank_capture_mode != "manual"
        or order.status != "new" or order.payment_method == "sbp"
    ):
        return None
    if not await customer_notification_enabled(session=session, event="payment"):
        return None
    value = f"{payment.amount:.2f} ₽".replace(".", ",")
    if reserved:
        outcome = "Деньги в резерве"
        message = f"Банк зарезервировал {value}. Итоговую сумму спишем после сборки."
    else:
        outcome = "Платёж отменён" if payment.status == "cancelled" else "Ошибка оплаты"
        if order.status in {"cancelled", "canceled"}:
            message = f"Заказ отменён. Сумма платежа — {value}."
        elif order.status == "pending_payment":
            message = f"К оплате {value}. В заказе можно оплатить снова."
        else:
            message = f"Платёж на {value} не прошёл. Проверьте статус заказа."
    title = f"{outcome} · {order.order_number}"
    notice = await notification_repository.create(
        session=session, user_id=order.user_id, order_id=order.id, type="payment", title=title, message=message,
    )
    return {"user_id": order.user_id, "title": title, "body": message, "url": order_notice_url(order, notice)}


async def push_payment_update(*, session, web_push_service, push_subscription_repository, update) -> None:
    if not update or web_push_service is None or push_subscription_repository is None:
        return
    try:
        await web_push_service.send_to_user(
            session=session, push_subscription_repository=push_subscription_repository, **update,
        )
    except Exception as error:
        logger.warning("Failed to send payment status Web Push: %s", type(error).__name__)


async def _pickup_details(session, order) -> str:
    schedule = []
    if day := getattr(order, "delivery_date", None):
        schedule.append(day.strftime("%d.%m"))
    if slot_id := getattr(order, "delivery_time_slot_id", None):
        slot = await DeliveryTimeSlotRepository().get_by_id(session=session, slot_id=slot_id)
        if slot is not None:
            schedule.append(slot.label or f"{slot.start_time:%H:%M}–{slot.end_time:%H:%M}")
    address = ""
    if point_id := getattr(order, "pickup_point_id", None):
        point = await PickupPointRepository().get_by_id(session=session, pickup_point_id=point_id)
        if point is not None:
            address = (point.address or "").strip() or point.name
            city = (point.city or "").strip()
            if city and city.casefold() not in address.casefold():
                address = f"{city}, {address}"
            if len(address) > 90:
                address = f"{address[:89]}…"
    return " · ".join(filter(None, (", ".join(schedule), address)))


def cancellation_body(order, *, staff: bool = False) -> str:
    method = "Самовывоз" if getattr(order, "delivery_type", None) == "pickup" else "Доставка"
    total = getattr(order, "final_price", None)
    amount = "" if total is None else f" · {total} ₽".replace(".", ",")
    actor = getattr(order, "cancelled_by", None)
    payment = getattr(order, "payment_status", None)
    if staff:
        source = {"customer": "Покупатель отменил заказ. ", "admin": "Магазин отменил заказ. "}.get(actor, "")
        action = f"{source}Остановите обработку."
    else:
        action = "Заказ отменил магазин." if actor == "admin" else ""
    if payment in {"unpaid", "failed", "cancelled", "canceled"}:
        fact = "Оплаты нет." if staff else "Оплачивать заказ не нужно."
    elif payment == "refunded":
        fact = "Возврат оформлен полностью."
    elif payment == "partial_refunded":
        fact = "Частичный возврат оформлен. Подробности в заказе."
    elif payment == "paid":
        fact = "Заказ оплачен. Проверьте возврат." if staff else "Статус возврата можно проверить в заказе."
    elif payment == "waiting_for_capture":
        fact = "Проверьте снятие резерва на карте." if staff else "Статус резерва на карте уточните в банке."
    else:
        fact = "Статус оплаты можно проверить в заказе."
    return " ".join(part for part in (f"{method}{amount}.", action, fact) if part)


async def record_order_cancellation(*, session, order, notification_repository):
    if notification_repository is None or not await customer_notification_enabled(session=session, event="order_status"):
        return None
    title, body = order_notice(order, "cancelled")
    reason = getattr(order, "cancel_reason", None)
    return await notification_repository.create(
        session=session, user_id=order.user_id, order_id=getattr(order, "id", None), type="order_status",
        title=title, message=f"Причина: {reason}" if reason else body, push_body=body,
    )


async def send_cancellation_after_commit(
    *, notification_service, session, order, notice, email_service, telegram_service,
    web_push_service, push_subscription_repository,
) -> None:
    try:
        await notification_service.notify_order_cancelled(
            email_service=email_service,
            telegram_service=telegram_service,
            order=order,
            session=session,
            notice=notice,
            web_push_service=web_push_service,
            push_subscription_repository=push_subscription_repository,
        )
    except Exception as error:
        logger.warning("Failed to dispatch committed order cancellation: %s", type(error).__name__)


def order_notice(
    order, status: str, *, previous_total: Decimal | None = None, prepaid: bool = False,
    pickup_details: str = "",
) -> tuple[str, str]:
    number = f"Заказ {order.order_number}"
    pickup = getattr(order, "delivery_type", None) == "pickup"
    method = "Самовывоз" if pickup else "Доставка"
    total = getattr(order, "final_price", None)
    amount = "" if total is None else f" · {total} ₽".replace(".", ",")
    if status in {"new", "created", "pending_payment"}:
        if (status == "pending_payment" or getattr(order, "payment_method", None) in {"online", "sbp"}) and (
            getattr(order, "payment_status", None) in {"unpaid", "failed", "cancelled", "canceled"}
        ):
            return f"{number} ждёт оплаты", f"{method}{amount}. Откройте заказ, чтобы оплатить его."
        return f"{number} оформлен", f"{method}{amount}. Магазин проверит наличие и подтвердит заказ."
    if status in {"pending", "awaiting_confirmation", "processing", "in_progress"}:
        return f"{number} на проверке", f"{method}{amount}. Магазин проверяет наличие товаров."
    if status == "confirmed":
        return f"{number} подтверждён", f"{method}{amount}. Следующий этап — сборка заказа."
    if status == "paid":
        return f"Оплата получена · {order.order_number}", f"{number}{amount}. Способ получения — {method.lower()}."
    if status == "refund":
        return f"Возврат по заказу {order.order_number} оформлен", (
            "Статус возврата можно посмотреть в заказе. Срок зачисления зависит от вашего банка."
        )
    if status == "assembling":
        return f"Собираем заказ {order.order_number}", (
            "Дождитесь сообщения о готовности, прежде чем идти в магазин." if pickup
            else "После сборки передадим продукты курьеру."
        )
    if status in {"assembled", "delivering"} and previous_total is not None and total is not None and previous_total > total:
        difference = f"{previous_total - total:.2f} ₽".replace(".", ",")
        final = f"{total:.2f} ₽".replace(".", ",")
        if getattr(order, "payment_method", None) == "on_delivery":
            payment = f"После взвешивания к оплате при получении {final}. Сумма уменьшилась на {difference}."
        elif prepaid:
            payment = f"После взвешивания заказ стоит {final}. Оформили возврат {difference}."
        else:
            payment = f"После взвешивания списали из резерва {final}. Остаток {difference} не списан."
        if status == "delivering":
            return f"{number} в пути", f"{payment} Курьер везёт заказ."
        next_step = "Сообщим, когда можно забрать заказ." if pickup else "Дальше передадим заказ курьеру."
        return f"{number} собран", f"{payment} {next_step}"
    if status == "assembled":
        return f"{number} собран", (
            "Заказ ещё готовят к выдаче. Сообщим, когда можно будет забрать." if pickup
            else "Товары упакованы. Следующий этап — передача курьеру."
        )
    if status == "ready_for_pickup":
        text = f"Заберите заказ {pickup_details}." if pickup_details else "Заберите заказ в выбранном магазине."
        if getattr(order, "payment_status", None) == "paid":
            text += " Уже оплачено."
        elif getattr(order, "payment_method", None) == "on_delivery" and total is not None:
            text += f" К оплате {total:.2f} ₽.".replace(".", ",", 1)
        return f"{number} готов к выдаче", text
    if status in {"in_delivery", "delivering"}:
        return f"Курьер уже в пути{amount}", f"Курьер везёт заказ {order.order_number}. Будьте на связи."
    if status in {"completed", "delivered", "done"}:
        return (f"{number} выдан" if pickup else f"{number} доставлен"), f"{method}{amount}. Состав покупки — в заказе."
    if status in {"cancelled", "canceled"}:
        return f"{number} отменён", cancellation_body(order)
    return f"{number} · {get_order_status_label(status)}", f"{method}{amount}. Откройте историю заказа."


async def customer_notification_enabled(*, session, event: Literal["order_created", "order_status", "payment", "delivery"]) -> bool:
    if session is None:
        return True
    notification_settings = await NotificationSettingsRepository().get(session=session)
    return notification_settings is None or bool(getattr(notification_settings, f"notify_customer_{event}"))


class EmailService:
    async def send_email(self, *, email: str, subject: str, message: str, from_email: str | None = None, sender_name: str | None = None) -> None:
        if not settings.email_notifications.enabled:
            raise NotificationEmailDisabledError
        sender_address = from_email or settings.email_notifications.from_email
        if not settings.email_notifications.host or not sender_address:
            raise NotificationSendError("Настройки Email не заполнены полностью")

        email_message = EmailMessage()
        email_message["Subject"] = subject
        email_message["From"] = formataddr((" ".join((sender_name or "").split()), sender_address))
        email_message["To"] = email
        email_message.set_content(message)
        try:
            await asyncio.to_thread(self._send_email_notification, email_message)
        except Exception as error:
            logger.warning("Email provider failed: %s", type(error).__name__)
            raise NotificationSendError(type(error).__name__) from error

    def _send_email_notification(self, message: EmailMessage) -> None:
        with smtplib.SMTP(settings.email_notifications.host, settings.email_notifications.port, timeout=10) as smtp:
            if settings.email_notifications.use_tls:
                smtp.starttls(context=ssl.create_default_context())
            if settings.email_notifications.username:
                smtp.login(settings.email_notifications.username, settings.email_notifications.password)
            smtp.send_message(message)

    async def send_password_reset_email(
        self,
        *,
        email: str,
        reset_link: str,
    ) -> None:
        host = settings.smtp.host or settings.email_notifications.host
        from_email = settings.smtp.from_email or settings.email_notifications.from_email
        if not host or not from_email:
            return

        message = EmailMessage()
        message["Subject"] = "Восстановление пароля"
        message["From"] = from_email
        message["To"] = email
        message.set_content(
            "Для установки нового пароля перейдите по ссылке:\n"
            f"{reset_link}\n\n"
            "Если вы не запрашивали восстановление пароля, проигнорируйте это письмо.",
        )

        await asyncio.to_thread(self._send_message, message)

    async def send_register_otp_email(
        self,
        *,
        email: str,
        code: str,
    ) -> None:
        from_email = settings.smtp.from_email or settings.email_notifications.from_email or "no-reply@grocerystore.local"
        host = settings.smtp.host or settings.email_notifications.host

        message = EmailMessage()
        message["Subject"] = f"{code} — ваш код подтверждения в магазине «Победа»"
        message["From"] = from_email
        message["To"] = email
        ttl_seconds = settings.register_otp.otp_ttl_seconds
        lifetime = f"{ttl_seconds // 60} мин." if ttl_seconds % 60 == 0 else f"{ttl_seconds} сек."

        plain_text = (
            f"Здравствуйте!\n\n"
            f"Ваш проверочный код в магазине «Победа» — {code}\n\n"
            f"Код действителен в течение {lifetime} Никому не сообщайте его.\n\n"
            f"С уважением,\nКоманда магазина «Победа»"
        )
        message.set_content(plain_text)

        html_content = f"""<!DOCTYPE html>
<html lang="ru">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1.0">
  <title>Код подтверждения</title>
</head>
<body style="margin: 0; padding: 0; background-color: #f1f5f9; font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, Helvetica, Arial, sans-serif; -webkit-font-smoothing: antialiased;">
  <table width="100%" border="0" cellspacing="0" cellpadding="0" style="background-color: #f1f5f9; padding: 36px 16px;">
    <tr>
      <td align="center">
        <table width="100%" border="0" cellspacing="0" cellpadding="0" style="max-width: 500px; background-color: #ffffff; border-radius: 20px; overflow: hidden; box-shadow: 0 10px 25px -5px rgba(15, 23, 42, 0.08); border: 1px solid #e2e8f0;">
          <tr>
            <td style="background: linear-gradient(135deg, #059669 0%, #0d9488 100%); padding: 32px 30px; text-align: center;">
              <div style="display: inline-block; background-color: rgba(255, 255, 255, 0.2); border-radius: 14px; padding: 10px 14px; margin-bottom: 10px; font-size: 28px; line-height: 1;">
                🛒
              </div>
              <h1 style="margin: 0; color: #ffffff; font-size: 22px; font-weight: 800; letter-spacing: -0.3px;">Победа</h1>
              <p style="margin: 4px 0 0; color: #d1fae5; font-size: 13px; font-weight: 500;">Свежие продукты к вашему столу</p>
            </td>
          </tr>
          <tr>
            <td style="padding: 32px 32px 28px;">
              <h2 style="margin: 0 0 10px; color: #0f172a; font-size: 19px; font-weight: 700; text-align: center;">Подтверждение почты</h2>
              <p style="margin: 0 0 22px; color: #475569; font-size: 14px; line-height: 1.6; text-align: center;">
                Введите этот код в магазине «Победа», чтобы подтвердить почту.
              </p>
              <table width="100%" border="0" cellspacing="0" cellpadding="0" style="margin: 24px 0;">
                <tr>
                  <td align="center">
                    <div style="background-color: #f0fdf4; border: 2px dashed #059669; border-radius: 16px; padding: 18px 30px; display: inline-block; text-align: center;">
                      <span style="font-family: 'Courier New', Courier, monospace, monospace; font-size: 40px; font-weight: 800; letter-spacing: 12px; color: #065f46; display: inline-block; padding-left: 12px;">
                        {code}
                      </span>
                    </div>
                  </td>
                </tr>
              </table>
              <table width="100%" border="0" cellspacing="0" cellpadding="0" style="background-color: #f8fafc; border-radius: 12px; padding: 14px 18px; margin-bottom: 22px; border: 1px solid #f1f5f9;">
                <tr>
                  <td>
                    <p style="margin: 0 0 4px; font-size: 12.5px; color: #334155;">
                      ⏱ <strong>Срок действия:</strong> код активен <strong>{lifetime}</strong>
                    </p>
                    <p style="margin: 0; font-size: 12.5px; color: #334155;">
                      🔒 <strong>Безопасность:</strong> никогда и никому не передавайте этот код.
                    </p>
                  </td>
                </tr>
              </table>
              <p style="margin: 0; color: #94a3b8; font-size: 11.5px; line-height: 1.5; text-align: center;">
                Если вы не запрашивали код, просто проигнорируйте это письмо.
              </p>
            </td>
          </tr>
          <tr>
            <td style="background-color: #f8fafc; border-top: 1px solid #e2e8f0; padding: 18px 30px; text-align: center;">
              <p style="margin: 0 0 3px; font-size: 12px; font-weight: 600; color: #64748b;">
                Команда магазина «Победа»
              </p>
              <p style="margin: 0; font-size: 11px; color: #94a3b8;">
                © 2026 «Победа». Все права защищены.
              </p>
            </td>
          </tr>
        </table>
      </td>
    </tr>
  </table>
</body>
</html>"""
        message.add_alternative(html_content, subtype="html")

        if not host:
            raise NotificationSendError("Отправка кодов подтверждения не настроена")

        try:
            await asyncio.to_thread(self._send_message, message)
            logger.info("✉️ [SMTP] Код подтверждения отправлен на %s", email)
        except Exception as err:
            logger.warning("Не удалось отправить код подтверждения через SMTP: %s", type(err).__name__)
            raise NotificationSendError("Не удалось отправить код подтверждения") from err

    def _send_message(self, message: EmailMessage) -> None:
        if settings.smtp.host:
            host, port = settings.smtp.host, settings.smtp.port
            user, password = settings.smtp.user, settings.smtp.password
        else:
            host, port = settings.email_notifications.host, settings.email_notifications.port
            user, password = settings.email_notifications.username, settings.email_notifications.password
        use_tls = settings.email_notifications.use_tls

        with smtplib.SMTP(host, port, timeout=10) as smtp:
            if use_tls:
                smtp.starttls(context=ssl.create_default_context())
            if user:
                smtp.login(user, password)
            smtp.send_message(message)

    async def send_order_created_email(self, *, email: str, order_number: str, from_email: str | None = None, sender_name: str | None = None) -> None:
        await self.send_email(email=email, subject=f"Заказ {order_number} создан",
            message=f"Ваш заказ {order_number} создан.", from_email=from_email, sender_name=sender_name)

    async def send_order_cancelled_email(self, *, email: str, order_number: str, from_email: str | None = None, sender_name: str | None = None) -> None:
        await self.send_email(email=email, subject=f"Заказ {order_number} отменён",
            message=f"Ваш заказ {order_number} отменён.", from_email=from_email, sender_name=sender_name)

    async def send_order_status_changed_email(self, *, email: str, order_number: str, status: str, from_email: str | None = None, sender_name: str | None = None) -> None:
        await self.send_email(email=email, subject=f"Статус заказа {order_number} изменён",
            message=f"Статус заказа {order_number}: {status}.", from_email=from_email, sender_name=sender_name)

    async def send_order_confirmed_email(self, *, email: str, order_number: str, from_email: str | None = None, sender_name: str | None = None) -> None:
        await self.send_email(email=email, subject=f"Заказ {order_number} подтверждён",
            message=f"Ваш заказ {order_number} подтверждён.", from_email=from_email, sender_name=sender_name)

    async def send_payment_success_email(self, *, email: str, order_number: str, from_email: str | None = None, sender_name: str | None = None) -> None:
        await self.send_email(email=email, subject=f"Заказ {order_number} оплачен",
            message=f"Оплата заказа {order_number} успешно получена.", from_email=from_email, sender_name=sender_name)

    async def send_refund_created_email(self, *, email: str, order_number: str, from_email: str | None = None, sender_name: str | None = None) -> None:
        await self.send_email(email=email, subject=f"По заказу {order_number} создан возврат",
            message=f"По заказу {order_number} создан возврат.", from_email=from_email, sender_name=sender_name)

def admin_order_messages(order, *, items=(), store=None, address=None, slot=None, points=0, promo=None):
    def clean(value):
        return " ".join(str(value or "").split())

    def money(value):
        return f"{value:.2f} ₽".replace(".", ",")

    def timestamp(value):
        local = value.astimezone(settings.tz) if value.tzinfo else value
        return local.strftime("%d.%m.%Y, %H:%M")

    lines = [f"Новый заказ {order.order_number}"]
    if created := getattr(order, "created_date", None):
        lines.append(timestamp(created))
    if status := getattr(order, "status", None):
        lines.append(get_order_status_label(status))
    lines.extend(["", f"Покупатель · {clean(getattr(order, 'customer_name', ''))} (ID {order.user_id})"])
    for field in ("customer_phone", "customer_email"):
        if value := getattr(order, field, None):
            lines.append(clean(value))

    delivery = getattr(order, "delivery_type", None) == "delivery"
    lines.extend(["", "Доставка" if delivery else "Самовывоз"])
    if store:
        location = ", ".join(dict.fromkeys(clean(getattr(store, k)) for k in ("name", "city", "address")
                                           if getattr(store, k, None)))
        lines.append(f"Магазин · {location}")
    if delivery and address:
        parts = [address.city, address.street, address.house]
        for field, label in (("building", "корп."), ("apartment", "кв."), ("entrance", "подъезд"),
                             ("floor", "этаж"), ("intercom", "домофон")):
            if value := getattr(address, field, None):
                parts.append(f"{label} {value}")
        lines.append("Адрес · " + ", ".join(clean(part) for part in parts if part))
        if getattr(address, "comment", None):
            lines.append(f"Для курьера · {clean(address.comment)}")
    if when := getattr(order, "preorder_at", None):
        lines.append(f"Предзаказ · {timestamp(when)}")
    elif day := getattr(order, "delivery_date", None):
        interval = f" · {slot.start_time:%H:%M}–{slot.end_time:%H:%M}" if slot else ""
        lines.append(f"{day:%d.%m.%Y}{interval}")
    if getattr(order, "leave_at_door", False):
        lines.append("Оставить у двери")
    if getattr(order, "dont_ring_doorbell", False):
        lines.append("Не звонить в дверь")
    policy = {"call": "позвонить", "replace": "подобрать замену", "remove": "убрать из заказа"}
    if choice := policy.get(getattr(order, "substitution_policy", None)):
        lines.append(f"Если товара нет · {choice}")
    if getattr(order, "comment", None):
        lines.append(f"Комментарий · {clean(order.comment)}")

    if items:
        lines.extend(["", f"Состав заказа · {len(items)} поз."])
        for index, item in enumerate(items, 1):
            quantity = format(Decimal(str(item.quantity)).normalize(), "f").replace(".", ",")
            lines.append(f"{index}. {clean(item.product_name)}\n"
                         f"{quantity} {clean(item.unit)} × {money(item.price)} = {money(item.final_price)}")
    lines.append("")
    if getattr(order, "subtotal", None) is not None:
        lines.append(f"Товары · {money(order.subtotal)}")
    if getattr(order, "discount_amount", None):
        lines.append(f"Скидка магазина · −{money(order.discount_amount)}")
    if getattr(order, "promo_discount_amount", None):
        lines.append(f"Промокод {clean(promo)} · −{money(order.promo_discount_amount)}")
    if points:
        lines.append(f"Бонусы · −{money(points)}")
    if delivery:
        lines.append(f"Доставка · {money(order.delivery_price)}")
    lines.append(f"Итого · {money(order.final_price)}")
    method = {"on_delivery": "При получении", "online": "Онлайн", "sbp": "СБП"}
    if mode := getattr(order, "payment_method", None):
        status = get_payment_status_label(order.payment_status)
        lines.append(" · ".join(filter(None, (method.get(mode, mode), status))))

    message = ""
    for line in lines:
        # Сохраняем позицию целиком, включая количество и стоимость.
        if len((message + "\n" + line).encode("utf-16-le")) > 8000:
            yield message.rstrip()
            message = f"Заказ {order.order_number} · продолжение"
        message = f"{message}\n{line}" if message else line
    yield message


class TelegramNotificationService:
    async def send_message(self, *, chat_id: str, message: str, session=None) -> None:
        if not settings.telegram.enabled:
            raise NotificationTelegramDisabledError
        if session is not None:
            notification_settings = await NotificationSettingsRepository().get(session=session)
            if notification_settings is not None and not notification_settings.telegram_enabled:
                raise NotificationTelegramDisabledError
        if not settings.telegram.bot_token:
            raise NotificationSendError("Токен Telegram-бота не настроен")

        await asyncio.to_thread(self._send_telegram_message, chat_id, message)

    def _send_telegram_message(self, chat_id: str, message: str) -> None:
        payload = urlencode({"chat_id": chat_id, "text": message, "disable_web_page_preview": "true"}).encode("utf-8")
        request = Request(
            f"https://api.telegram.org/bot{settings.telegram.bot_token}/sendMessage",
            data=payload,
            method="POST",
        )
        try:
            with urlopen(request, timeout=10) as response:
                result = json.load(response)
                if response.status >= 400 or not isinstance(result, dict) or result.get("ok") is not True:
                    raise NotificationSendError("Ошибка отправки сообщения в Telegram")
        except (URLError, OSError, ValueError) as error:
            raise NotificationSendError("Ошибка отправки сообщения в Telegram") from error

    async def notify_admin_password_reset_issue(
        self,
        *,
        user_id: int,
        login: str,
    ) -> None:
        logger.info(
            "Password reset requested for user without email: user_id=%s login=%s",
            user_id,
            login,
        )

    async def notify_admin_order_created(self, *, order, session=None, **details) -> None:
        logger.info("Order created: order_number=%s user_id=%s", order.order_number, order.user_id)
        if not settings.telegram.enabled:
            return
        try:
            notification_settings = await NotificationSettingsRepository().get(session=session) if session is not None else None
            if notification_settings is not None and (not notification_settings.telegram_enabled or not notification_settings.notify_admin_new_order):
                return
            chat_id = (notification_settings.telegram_admin_chat_id if notification_settings is not None else None) or settings.telegram.admin_chat_id
            if chat_id:
                for message in admin_order_messages(order, **details):
                    await self.send_message(chat_id=chat_id, message=message, session=session)
        except Exception as error:
            logger.warning("Failed to notify admin about new order: %s", type(error).__name__)

    async def notify_admin_order_cancelled(self, *, order_number: str, user_id: int) -> None:
        logger.info("Order cancelled: order_number=%s user_id=%s", order_number, user_id)

    async def notify_order_status_changed(self, *, order_number: str, user_id: int, status: str) -> None:
        logger.info("Order status changed: order_number=%s user_id=%s status=%s", order_number, user_id, status)

    async def notify_order_confirmed(self, *, order_number: str, user_id: int) -> None:
        logger.info("Order confirmed: order_number=%s user_id=%s", order_number, user_id)

    async def notify_admin_payment_success(self, *, order_number: str, user_id: int) -> None:
        logger.info("Payment succeeded: order_number=%s user_id=%s", order_number, user_id)

    async def notify_admin_refund_created(self, *, order_number: str, user_id: int) -> None:
        logger.info("Refund created: order_number=%s user_id=%s", order_number, user_id)


class NotificationService:
    async def _send_email_safely(self, send, *, session=None, **kwargs) -> None:
        try:
            if not settings.email_notifications.enabled:
                return
            if session is not None:
                notification_settings = await NotificationSettingsRepository().get(session=session)
                if notification_settings is not None:
                    if not notification_settings.email_enabled:
                        return
                    kwargs.update(from_email=notification_settings.email_from, sender_name=notification_settings.email_sender_name)
            await send(**kwargs)
        except Exception as exc:
            logger.warning("Failed to send customer notification email: %s", exc)

    async def get_user_notifications(
        self,
        *,
        session,
        redis_service,
        user,
        query: NotificationQueryParams,
        notification_repository,
        notification_cache_service,
    ) -> NotificationListResponse:
        if not user.is_active or user.is_deleted:
            raise InactiveUserError

        query_hash = build_query_hash(query.model_dump())
        version = await notification_cache_service.get_version(redis_service=redis_service, user_id=user.id)
        cached_notifications = await notification_cache_service.get(
            redis_service=redis_service,
            user_id=user.id,
            query_hash=query_hash,
            version=version,
        )
        if cached_notifications is not None:
            return cached_notifications

        items = await notification_repository.get_by_user_id(
            session=session,
            user_id=user.id,
            query=query,
        )
        total = await notification_repository.count_by_user_id(
            session=session,
            user_id=user.id,
            query=query,
        )
        unread_count = await notification_repository.count_unread_by_user_id(
            session=session,
            user_id=user.id,
        )
        pages = (total + query.limit - 1) // query.limit if total else 0
        response = NotificationListResponse(
            items=items,
            total=total,
            unread_count=unread_count,
            page=query.page,
            limit=query.limit,
            pages=pages,
        )
        await notification_cache_service.set(
            redis_service=redis_service,
            user_id=user.id,
            query_hash=query_hash,
            response=response,
            ttl_seconds=settings.notifications.cache_ttl_seconds,
            version=version,
        )
        return response

    async def mark_as_read(
        self,
        *,
        session,
        redis_service,
        user,
        notification_id: int,
        order_id: int | None = None,
        notification_repository,
        notification_cache_service,
    ) -> NotificationResponse:
        if not user.is_active or user.is_deleted:
            raise InactiveUserError

        notification = await notification_repository.get_by_id(session=session, notification_id=notification_id)
        if notification is None:
            raise NotificationNotFoundError
        if notification.user_id != user.id:
            raise NotificationAccessDeniedError
        if order_id is not None and notification.order_id != order_id:
            raise NotificationNotFoundError

        notification = await notification_repository.mark_as_read(session=session, notification=notification)
        return NotificationResponse(
            id=notification.id,
            order_id=notification.order_id,
            type=notification.type,
            title=notification.title,
            message=notification.message,
            image_url=notification.image_url,
            is_read=notification.is_read,
            read_at=notification.read_at,
            created_at=notification.created_date,
        )

    async def send_test_email(
        self,
        *,
        session,
        user,
        data: TestEmailRequest,
        email_service: EmailService,
        notification_log_repository,
    ) -> MessageResponse:
        subject = data.subject or "Тестовое письмо"
        message = data.message or "Проверка отправки email"
        try:
            sender_kwargs = {}
            if session is not None:
                notification_settings = await NotificationSettingsRepository().get(session=session)
                if notification_settings is not None:
                    if not notification_settings.email_enabled:
                        raise NotificationEmailDisabledError
                    sender_kwargs = {"from_email": notification_settings.email_from, "sender_name": notification_settings.email_sender_name}
            await email_service.send_email(email=str(data.email), subject=subject, message=message, **sender_kwargs)
        except Exception as error:
            await notification_log_repository.create(
                session=session,
                channel="email",
                recipient=str(data.email),
                subject=subject,
                message=message,
                status="failed",
                error_message="Email-уведомления отключены" if isinstance(error, NotificationEmailDisabledError) else str(error) or "Ошибка отправки email",
                created_by=user.id,
            )
            raise

        await notification_log_repository.create(
            session=session,
            channel="email",
            recipient=str(data.email),
            subject=subject,
            message=message,
            status="sent",
            error_message=None,
            created_by=user.id,
        )
        return MessageResponse(message="Тестовое email-уведомление отправлено", email=data.email)

    async def send_test_telegram(
        self,
        *,
        session,
        user,
        data: TestTelegramRequest,
        telegram_service: TelegramNotificationService,
        notification_log_repository,
    ) -> MessageResponse:
        notification_settings = await NotificationSettingsRepository().get(session=session) if session is not None else None
        chat_id = data.chat_id or (notification_settings.telegram_admin_chat_id if notification_settings is not None else None) or settings.telegram.admin_chat_id
        if not chat_id:
            raise NotificationTelegramChatIdMissingError

        message = data.message or "Тестовое уведомление из интернет-магазина"
        try:
            await telegram_service.send_message(chat_id=chat_id, message=message, session=session)
        except Exception as error:
            await notification_log_repository.create(
                session=session,
                channel="telegram",
                recipient=chat_id,
                subject=None,
                message=message,
                status="failed",
                error_message="Telegram-уведомления отключены" if isinstance(error, NotificationTelegramDisabledError) else str(error) or "Ошибка отправки Telegram",
                created_by=user.id,
            )
            raise

        await notification_log_repository.create(
            session=session,
            channel="telegram",
            recipient=chat_id,
            subject=None,
            message=message,
            status="sent",
            error_message=None,
            created_by=user.id,
        )
        return MessageResponse(message="Тестовое Telegram-уведомление отправлено", chat_id=chat_id)

    async def notify_order_created(
        self,
        *,
        email_service: EmailService,
        telegram_service: TelegramNotificationService,
        order,
        session=None,
        web_push_service=None,
        push_subscription_repository=None,
        notification_repository=None,
        admin_details=None,
    ) -> None:
        await telegram_service.notify_admin_order_created(order=order, session=session, **(admin_details or {}))
        if not await customer_notification_enabled(session=session, event="order_created"):
            return
        title, message = order_notice(order, "created")
        notice = None
        if session is not None and notification_repository is not None:
            notice = await notification_repository.create(
                session=session, user_id=order.user_id, order_id=getattr(order, "id", None), type="order_status",
                title=title, message=message,
            )
        if order.customer_email:
            await self._send_email_safely(email_service.send_order_created_email, session=session, email=order.customer_email, order_number=order.order_number)
        if web_push_service is not None and push_subscription_repository is not None and session is not None and getattr(order, "user_id", None):
            await web_push_service.send_to_user(
                session=session,
                push_subscription_repository=push_subscription_repository,
                user_id=order.user_id,
                title=title,
                body=message,
                url=order_notice_url(order, notice),
            )

    async def notify_order_cancelled(
        self,
        *,
        email_service: EmailService,
        telegram_service: TelegramNotificationService,
        order,
        session=None,
        web_push_service=None,
        push_subscription_repository=None,
        notification_repository=None,
        notice=None,
    ) -> None:
        if not await customer_notification_enabled(session=session, event="order_status"):
            await telegram_service.notify_admin_order_cancelled(order_number=order.order_number, user_id=order.user_id)
            return
        title, message = order_notice(order, "cancelled")
        if notice is None and session is not None and notification_repository is not None:
            notice = await record_order_cancellation(
                session=session, order=order, notification_repository=notification_repository,
            )
        if order.customer_email:
            await self._send_email_safely(email_service.send_order_cancelled_email, session=session, email=order.customer_email, order_number=order.order_number)
        await telegram_service.notify_admin_order_cancelled(order_number=order.order_number, user_id=order.user_id)
        if web_push_service is not None and push_subscription_repository is not None and session is not None and getattr(order, "user_id", None):
            await web_push_service.send_to_user(
                session=session,
                push_subscription_repository=push_subscription_repository,
                user_id=order.user_id,
                title=title,
                body=message,
                url=order_notice_url(order, notice),
            )

    async def notify_order_status_changed(
        self,
        *,
        session,
        order,
        notification_repository,
        email_service: EmailService,
        telegram_service: TelegramNotificationService,
        web_push_service=None,
        push_subscription_repository=None,
        previous_total: Decimal | None = None,
        prepaid: bool = False,
    ) -> None:
        event = "delivery" if order.status in {"delivering", "in_delivery", "delivered"} else "order_status"
        if not await customer_notification_enabled(session=session, event=event):
            return
        pickup = order.status == "ready_for_pickup" and getattr(order, "delivery_type", None) == "pickup"
        title, message = order_notice(
            order, order.status, previous_total=previous_total, prepaid=prepaid,
            pickup_details=await _pickup_details(session, order) if pickup else "",
        )
        status_label = get_order_status_label(order.status)
        notice = await notification_repository.create(
            session=session,
            user_id=order.user_id,
            order_id=getattr(order, "id", None),
            type="order_status",
            title=title,
            message=message,
        )
        if order.customer_email:
            await self._send_email_safely(email_service.send_order_status_changed_email,
                session=session,
                email=order.customer_email,
                order_number=order.order_number,
                status=status_label,
            )
        await telegram_service.notify_order_status_changed(
            order_number=order.order_number,
            user_id=order.user_id,
            status=order.status,
        )
        if web_push_service is not None and push_subscription_repository is not None and getattr(order, "user_id", None):
            await web_push_service.send_to_user(
                session=session,
                push_subscription_repository=push_subscription_repository,
                user_id=order.user_id,
                title=title,
                body=message,
                url=order_notice_url(order, notice),
            )

    async def notify_order_confirmed(
        self,
        *,
        session,
        order,
        notification_repository,
        email_service: EmailService,
        telegram_service: TelegramNotificationService,
        web_push_service=None,
        push_subscription_repository=None,
    ) -> None:
        if not await customer_notification_enabled(session=session, event="order_status"):
            return
        title, message = order_notice(order, "confirmed")
        notice = await notification_repository.create(
            session=session,
            user_id=order.user_id,
            order_id=getattr(order, "id", None),
            type="order_status",
            title=title,
            message=message,
        )
        if order.customer_email:
            await self._send_email_safely(email_service.send_order_confirmed_email,
                session=session,
                email=order.customer_email,
                order_number=order.order_number,
            )
        await telegram_service.notify_order_confirmed(order_number=order.order_number, user_id=order.user_id)
        if web_push_service is not None and push_subscription_repository is not None and getattr(order, "user_id", None):
            await web_push_service.send_to_user(
                session=session,
                push_subscription_repository=push_subscription_repository,
                user_id=order.user_id,
                title=title,
                body=message,
                url=order_notice_url(order, notice),
            )

    async def notify_payment_success(
        self,
        *,
        email_service: EmailService,
        telegram_service: TelegramNotificationService,
        order,
        session=None,
        web_push_service=None,
        push_subscription_repository=None,
        notification_repository=None,
        notice=None,
    ) -> None:
        if not await customer_notification_enabled(session=session, event="payment"):
            await telegram_service.notify_admin_payment_success(order_number=order.order_number, user_id=order.user_id)
            return
        title, message = order_notice(order, "paid")
        if notice is None and session is not None and notification_repository is not None:
            notice = await notification_repository.create(
                session=session, user_id=order.user_id, order_id=getattr(order, "id", None), type="payment",
                title=title, message=message,
            )
        if order.customer_email:
            await self._send_email_safely(email_service.send_payment_success_email, session=session, email=order.customer_email, order_number=order.order_number)
        await telegram_service.notify_admin_payment_success(order_number=order.order_number, user_id=order.user_id)
        if web_push_service is not None and push_subscription_repository is not None and session is not None and getattr(order, "user_id", None):
            await web_push_service.send_to_user(
                session=session,
                push_subscription_repository=push_subscription_repository,
                user_id=order.user_id,
                title=title,
                body=message,
                url=order_notice_url(order, notice),
            )

    async def notify_refund_created(
        self,
        *,
        email_service: EmailService,
        telegram_service: TelegramNotificationService,
        order,
        session=None,
        web_push_service=None,
        push_subscription_repository=None,
        notification_repository=None,
        refund_amount: Decimal | None = None,
        refund_status: str | None = None,
    ) -> None:
        if not await customer_notification_enabled(session=session, event="payment"):
            await telegram_service.notify_admin_refund_created(order_number=order.order_number, user_id=order.user_id)
            return
        title, message = order_notice(order, "refund")
        if refund_amount is not None:
            amount = f"{refund_amount:.2f} ₽".replace(".", ",")
            if refund_status == "succeeded":
                message = f"Оформили возврат {amount}. Срок зачисления зависит от вашего банка."
            elif refund_status == "pending":
                title = f"Возврат по заказу {order.order_number} в обработке"
                message = f"Отправили запрос на возврат {amount}. Проверить статус можно в заказе."
        notice = None
        if session is not None and notification_repository is not None:
            notice = await notification_repository.create(
                session=session, user_id=order.user_id, order_id=getattr(order, "id", None), type="payment",
                title=title, message=message,
            )
        if order.customer_email:
            await self._send_email_safely(email_service.send_refund_created_email, session=session, email=order.customer_email, order_number=order.order_number)
        await telegram_service.notify_admin_refund_created(order_number=order.order_number, user_id=order.user_id)
        if web_push_service is not None and push_subscription_repository is not None and session is not None and getattr(order, "user_id", None):
            await web_push_service.send_to_user(
                session=session,
                push_subscription_repository=push_subscription_repository,
                user_id=order.user_id,
                title=title, body=message,
                url=order_notice_url(order, notice),
            )

    async def notify_stock_replenished(
        self,
        *,
        session,
        product,
        stock_alerts,
        email_service=None,
        sms_service=None,
        email_from=None,
        email_sender_name=None,
        web_push_service=None,
        push_subscription_repository=None,
    ) -> int:
        notified = 0
        for alert in stock_alerts:
            if getattr(alert, "is_notified", False):
                continue
            delivered = False
            message = f"«{product.name}» снова доступен для заказа."
            if email_service is not None and getattr(alert, "email", None):
                try:
                    await email_service.send_email(email=alert.email, subject="Товар снова в наличии", message=message,
                        from_email=email_from, sender_name=email_sender_name)
                    delivered = True
                except Exception as error:
                    logger.warning("Stock email delivery failed: %s", type(error).__name__)
            if sms_service is not None and getattr(alert, "phone", None):
                try:
                    await sms_service.send_message(phone=alert.phone, message=message)
                    delivered = True
                except Exception as error:
                    logger.warning("Stock SMS delivery failed: %s", type(error).__name__)
            if web_push_service is not None and push_subscription_repository is not None and getattr(alert, "user_id", None):
                target_url = f"/product/{product.slug}" if getattr(product, "slug", None) else "/catalog"
                sent = await web_push_service.send_to_user(
                    session=session,
                    push_subscription_repository=push_subscription_repository,
                    user_id=alert.user_id,
                    title="Товар снова в наличии",
                    body=f"«{product.name}» снова доступен для заказа.",
                    url=target_url,
                )
                delivered = delivered or bool(sent)
            if delivered:
                alert.is_notified = True
                notified += 1
        return notified

    async def notify_loyalty_points_credited(
        self,
        *,
        session,
        user_id: int,
        points: int,
        reason: str = "за покупку",
        web_push_service=None,
        push_subscription_repository=None,
    ) -> None:
        if web_push_service is not None and push_subscription_repository is not None and user_id:
            await web_push_service.send_to_user(
                session=session,
                push_subscription_repository=push_subscription_repository,
                user_id=user_id,
                title=f"Бонусы {reason} · +{points}",
                body="Проверьте новый баланс и историю начислений в разделе бонусов.",
                url="/profile/loyalty",
            )

    async def notify_payment_failed(
        self,
        *,
        session,
        order,
        web_push_service=None,
        push_subscription_repository=None,
    ) -> None:
        if not await customer_notification_enabled(session=session, event="payment"):
            return
        if web_push_service is not None and push_subscription_repository is not None and getattr(order, "user_id", None):
            order_id = getattr(order, "id", None)
            target_url = f"/profile/orders/{order_id}" if order_id else "/profile/orders"
            await web_push_service.send_to_user(
                session=session,
                push_subscription_repository=push_subscription_repository,
                user_id=order.user_id,
                title=f"Заказ {order.order_number} не оплачен",
                body="Платёж не прошёл. Проверьте статус платежа в заказе перед повторной оплатой.",
                url=target_url,
            )

    async def notify_abandoned_cart(
        self,
        *,
        session,
        user_id: int,
        items_count: int = 1,
        web_push_service=None,
        push_subscription_repository=None,
    ) -> None:
        if web_push_service is not None and push_subscription_repository is not None and user_id:
            await web_push_service.send_to_user(
                session=session,
                push_subscription_repository=push_subscription_repository,
                user_id=user_id,
                title="Заказ ещё не оформлен",
                body=f"Позиций в корзине — {items_count}. Проверьте количество и выберите время получения.",
                url="/cart",
            )
