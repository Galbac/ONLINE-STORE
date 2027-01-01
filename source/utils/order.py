from decimal import Decimal
import re

from source.utils.user_profile import validate_phone
from source.utils.money import validate_calculated_amount


def verified_customer_email(user, phone: str) -> str | None:
    if not user or not user.is_active or user.is_deleted or not getattr(user, "is_email_verified", False):
        return None
    return user.email if user.phone == phone else None


def normalize_phone(phone: str) -> str:
    if not isinstance(phone, str):
        raise ValueError("Телефон должен быть строкой")
    if re.fullmatch(r"[+0-9()\s-]+", phone) is None:
        raise ValueError("Неверный формат телефона")
    normalized = "".join(char for char in phone.strip() if char.isdigit() or char == "+")
    if normalized.startswith("8") and len(normalized) == 11:
        normalized = f"+7{normalized[1:]}"
    elif normalized.startswith("7") and len(normalized) == 11:
        normalized = f"+{normalized}"
    return validate_phone(normalized)


def validate_delivery_type(value: str) -> str:
    if value not in {"delivery", "pickup"}:
        raise ValueError("Неверный тип доставки")
    return value


def validate_payment_method(value: str) -> str:
    if value not in {"online", "on_delivery"}:
        raise ValueError("Неверный способ оплаты")
    return value


def validate_order_status(value: str | None) -> str | None:
    if value is None:
        return None
    normalized = value.strip()
    return normalized or None


def validate_payment_status(value: str | None) -> str | None:
    if value is None:
        return None
    normalized = value.strip()
    return normalized or None


def calculate_order_totals(*, subtotal: Decimal, discount_amount: Decimal, promo_discount_amount: Decimal, delivery_price: Decimal) -> Decimal:
    for amount in (subtotal, discount_amount, promo_discount_amount, delivery_price):
        validate_calculated_amount(amount)
    final_price = subtotal - discount_amount - promo_discount_amount + delivery_price
    return validate_calculated_amount(max(final_price, Decimal("0")))


def generate_order_number(*, prefix: str, order_id: int) -> str:
    return f"{prefix}-{order_id:06d}"


def is_order_cancel_allowed(*, status: str, allowed_statuses: set[str]) -> bool:
    return status in allowed_statuses or (status == "created" and "new" in allowed_statuses)


def normalize_cancel_reason(reason: str | None) -> str | None:
    if reason is None:
        return None
    if not isinstance(reason, str):
        raise ValueError("Причина отмены должна быть строкой")
    normalized = " ".join(reason.strip().split())
    return normalized or None


def get_order_status_label(status: str) -> str:
    labels = {
        "new": "Новый",
        "created": "Создан",
        "pending": "Ожидает подтверждения",
        "pending_payment": "Ожидает оплаты",
        "confirmed": "Подтверждён",
        "awaiting_confirmation": "Ожидает подтверждения",
        "paid": "Оплачен",
        "processing": "В обработке",
        "in_progress": "В обработке",
        "assembling": "Собирается",
        "assembled": "Собран",
        "ready_for_pickup": "Готов к выдаче",
        "delivering": "Доставляется",
        "in_delivery": "В пути",
        "delivered": "Доставлен",
        "completed": "Завершён",
        "done": "Выполнен",
        "cancelled": "Отменён",
        "canceled": "Отменён",
    }
    return labels.get(status, status)


def get_payment_status_label(status: str | None) -> str | None:
    if status is None:
        return None
    labels = {
        "unpaid": "Не оплачен",
        "pending": "Ожидает оплаты",
        "pending_payment": "Ожидает оплаты",
        "authorized": "Средства зарезервированы",
        "waiting_for_capture": "Средства зарезервированы",
        "paid": "Оплачен",
        "refunded": "Возвращён",
        "refund_pending": "Возврат обрабатывается",
        "partial_refunded": "Частичный возврат",
        "cancelled": "Отменён",
        "failed": "Ошибка оплаты",
    }
    return labels.get(status, status)


RESERVED_PAYMENT_STATUSES = frozenset({"authorized", "waiting_for_capture"})


def can_cancel_order_payment(*, order, payment) -> bool:
    return (
        order.status in {"pending_payment", "new", "confirmed", "awaiting_confirmation"}
        and order.payment_method in {"online", "sbp"}
        and order.payment_status in {"unpaid", "pending", *RESERVED_PAYMENT_STATUSES}
        and payment.status in {"pending", *RESERVED_PAYMENT_STATUSES}
        and payment.provider in {"yookassa", "tbank"}
        and bool(payment.provider_payment_id)
        and payment.order_id == order.id
        and payment.amount > 0
    )


def can_confirm_order_payment(*, order, payment, capture_mode: str) -> bool:
    return (
        capture_mode == "manual"
        and order.status in {"pending_payment", "new"}
        and order.payment_method in {"online", "sbp"}
        and order.payment_status in RESERVED_PAYMENT_STATUSES
        and payment.status in RESERVED_PAYMENT_STATUSES
        and payment.order_id == order.id
        and payment.provider == "yookassa"
        and bool(payment.provider_payment_id)
        and payment.amount == order.final_price
        and payment.amount > 0
    )


def build_order_next_action(*, status: str, payment_status: str | None):
    from source.schemas.pydantic.order import OrderNextActionResponse

    if status == "pending_payment" and payment_status == "unpaid":
        return OrderNextActionResponse(type="pay", label="Оплатить заказ")
    if status in {"new", "created", "confirmed", "awaiting_confirmation"}:
        if payment_status in {"paid", "partial_refunded", "authorized", "waiting_for_capture"}:
            return OrderNextActionResponse(type="contact_manager", label="Связаться с менеджером")
        return OrderNextActionResponse(type="cancel", label="Отменить заказ")
    if status in {"paid", "processing", "in_progress", "assembling", "assembled", "ready_for_pickup", "delivering", "in_delivery"}:
        return OrderNextActionResponse(type="contact_manager", label="Связаться с менеджером")
    if status in {"cancelled", "canceled"}:
        return OrderNextActionResponse(type="repeat", label="Повторить заказ")
    return None
