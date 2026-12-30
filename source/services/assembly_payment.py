from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal, ROUND_HALF_UP

from source.config.settings import settings
from source.errors.auth import OrderStatusTransitionError
from source.repositories.order_item import OrderItemRepository
from source.repositories.payment import PaymentRepository
from source.repositories.product import ProductRepository
from source.repositories.refund import RefundRepository
from source.services import tbank
from source.services.payment_cache import PaymentCacheService
from source.services.product_cache import ProductCacheService
from source.services.stock import StockService
from source.utils.order import RESERVED_PAYMENT_STATUSES


@dataclass
class ReleasedQuantity:
    product_id: int
    quantity: Decimal


def apply_weights(order, items, weights):
    lines = {line.id: line for line in items if line.product_type == "weight"}
    if not weights.keys() <= lines.keys():
        raise OrderStatusTransitionError
    released = []
    for line_id, quantity in weights.items():
        line = lines[line_id]
        if not 0 < quantity <= line.quantity:
            raise OrderStatusTransitionError
        if line.quantity == quantity:
            continue
        released.append(ReleasedQuantity(line.product_id, line.quantity - quantity))
        base = max(line.old_price or line.price, line.price)
        total = (base * quantity).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        final = (line.price * quantity).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        # Сохраняем уже согласованные скидки по промокоду, бонусы и доставку.
        order.subtotal += total - line.total_price
        order.discount_amount += total - final - line.discount_amount
        order.final_price += final - line.final_price
        line.quantity, line.total_price, line.final_price = quantity, total, final
        line.discount_amount = total - final
    if order.final_price <= order.delivery_price:
        raise OrderStatusTransitionError
    return released


async def settle_assembly(session, order, weights):
    """Вызывается под блокировкой заказа до перехода в статус «собран»."""
    reserved = order.payment_status in RESERVED_PAYMENT_STATUSES
    if not weights and not reserved:
        return None
    payment = await PaymentRepository().get_by_order_id(session=session, order_id=order.id)
    if getattr(order, "payment_method", None) == "on_delivery":
        if payment is not None or order.payment_status != "unpaid":
            raise OrderStatusTransitionError
    elif (
        payment is None or payment.provider != "tbank" or not payment.provider_payment_id
        or payment.amount != order.final_price or payment.status != order.payment_status
        or payment.status not in {*RESERVED_PAYMENT_STATUSES, "paid"} or payment.refund_status
    ):
        raise OrderStatusTransitionError
    products = []
    if weights:
        items = await OrderItemRepository().get_by_order_id(session=session, order_id=order.id)
        released = apply_weights(order, items, weights)
        if released:
            repository = ProductRepository()
            products = await repository.get_by_ids(
                session=session, product_ids=[r.product_id for r in released], for_update=True,
            )
            await StockService().release_reserved_items(
                session=session, product_repository=repository, products_by_id={p.id: p for p in products},
                order_items=released, store_id=order.fulfilling_store_id,
            )
    if payment is None:
        return (None, products) if products else None
    if reserved:
        await tbank.capture(payment, order.final_price)
        payment.amount = order.final_price
        payment.status = order.payment_status = "paid"
        payment.paid_at = datetime.now(settings.tz)
    elif payment.amount > order.final_price:
        difference = payment.amount - order.final_price
        remote_id = await tbank.refund(payment, difference, Decimal(0))
        await RefundRepository().create(
            session=session, payment_id=payment.id, amount=difference, currency=payment.currency,
            reason="Разница после взвешивания", status="succeeded", provider_refund_id=remote_id,
        )
        payment.refund_status = "partial_refunded"
        # Оплата покрывает пересчитанную стоимость заказа полностью.
    return payment.id, products


async def invalidate_settlement(redis_service, order, settlement):
    if settlement and redis_service is not None:
        payment_id, products = settlement
        if payment_id is not None:
            await PaymentCacheService().invalidate_detail(
                redis_service=redis_service, user_id=order.user_id, payment_id=payment_id,
            )
        if products:
            await ProductCacheService().invalidate_by_stock_changes(redis_service=redis_service, products=products)
