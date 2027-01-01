import json
from decimal import Decimal
from hashlib import sha256
from html import escape

from source.utils.schedule import preorder_label
from source.config.settings import settings
from source.errors.auth import AdminAuthAccessDeniedError, InactiveUserError, OrderNotFoundError, OrderPrintFormatError
from source.repositories.loyalty import LoyaltyRepository
from source.repositories.payment import PaymentRepository
from source.schemas.pydantic.order import AdminOrderPrintItemResponse, AdminOrderPrintResponse
from source.services.admin_auth import STAFF_ROLES


class AdminOrderPrintService:
    def _check_permission(self, *, user, permission_service) -> None:
        if not user.is_active or user.is_deleted:
            raise InactiveUserError
        if user.role not in STAFF_ROLES:
            raise AdminAuthAccessDeniedError
        permissions = permission_service.get_user_permissions(role=user.role)
        if "admin:orders:read" not in permissions and "admin:orders:print" not in permissions:
            raise AdminAuthAccessDeniedError

    async def get_print_data(
        self,
        *,
        session,
        user,
        order_id: int,
        permission_service,
        order_repository,
        order_item_repository,
        address_repository,
        pickup_point_repository,
        delivery_time_slot_repository,
    ) -> AdminOrderPrintResponse:
        self._check_permission(user=user, permission_service=permission_service)

        order = await order_repository.admin_get_by_id(session=session, order_id=order_id)
        if order is None:
            raise OrderNotFoundError
        assigned_store = getattr(user, "assigned_pickup_point_id", None)
        if assigned_store is not None and order.fulfilling_store_id != assigned_store:
            raise OrderNotFoundError

        order_items = await order_item_repository.get_by_order_id(
            session=session, order_id=order.id, include_product=True,
        )
        address = None
        if order.delivery_type == "delivery" and order.address_id is not None:
            address = await address_repository.get_by_id(session=session, address_id=order.address_id)
        pickup_point = None
        if order.delivery_type == "pickup" and order.pickup_point_id is not None:
            pickup_point = await pickup_point_repository.get_by_id(session=session, pickup_point_id=order.pickup_point_id)

        slot_id = getattr(order, "delivery_time_slot_id", None)
        slot = await delivery_time_slot_repository.get_by_id(session=session, slot_id=slot_id) if slot_id is not None else None
        slot_label = (slot.label or f"{slot.start_time:%H:%M}–{slot.end_time:%H:%M}") if slot is not None else preorder_label(order)
        picking_list = [
            (line.id, line.product_id, line.product_name, str(line.quantity), line.unit)
            for line in order_items
        ]
        revision = json.dumps([user.id, order.id, order.created_date.isoformat(), picking_list])
        payment = None
        if session is not None and getattr(order, "payment_method", None) in {"online", "sbp"}:
            payment = await PaymentRepository().get_by_order_id(session=session, order_id=order.id)
        return AdminOrderPrintResponse(
            payment_provider=payment.provider if payment else None,
            picking_revision=sha256(revision.encode()).hexdigest(),
            order_number=order.order_number,
            created_at=order.created_date,
            customer_name=order.customer_name,
            customer_phone=order.customer_phone,
            customer_email=order.customer_email,
            delivery_type=order.delivery_type,
            delivery_date=getattr(order, "delivery_date", None),
            delivery_time_slot_id=slot_id,
            delivery_time_slot_label=slot_label,
            address=self._format_address(address=address, pickup_point=pickup_point, delivery_type=order.delivery_type),
            items=[
                AdminOrderPrintItemResponse(
                    id=item.id,
                    product_type=getattr(item, "product_type", None),
                    name=item.product_name,
                    article=item.product.article if getattr(item, "product", None) else None,
                    preview_image_url=item.product.preview_image_url if getattr(item, "product", None) else None,
                    quantity=item.quantity,
                    unit=item.unit,
                    price=item.price,
                    final_price=item.final_price,
                    comment=None,
                )
                for item in order_items
            ],
            comment=order.comment,
            subtotal=order.subtotal,
            discount_amount=order.discount_amount,
            promo_discount_amount=order.promo_discount_amount,
            points_spent=await LoyaltyRepository.get_order_points_spent(session=session, order=order),
            delivery_price=order.delivery_price,
            final_price=order.final_price,
        )

    def validate_format(self, *, format: str) -> str:
        normalized_format = format.strip().lower()
        if normalized_format not in {"html", "json"}:
            raise OrderPrintFormatError
        return normalized_format

    def render_html(self, *, data: AdminOrderPrintResponse) -> str:
        delivery_date = data.delivery_date.strftime("%d.%m.%Y") if data.delivery_date is not None else "Не выбрана"
        slot_label = data.delivery_time_slot_label or (f"Интервал №{data.delivery_time_slot_id}" if data.delivery_time_slot_id is not None else "Не выбрано")
        created_at = data.created_at.astimezone(settings.tz) if data.created_at.tzinfo else data.created_at.replace(tzinfo=settings.tz)
        delivery_type = {"delivery": "Доставка курьером", "pickup": "Самовывоз"}.get(data.delivery_type, data.delivery_type)
        def money(amount: Decimal | int) -> str:
            return f"{amount:,.2f}".replace(",", " ").replace(".", ",") + " ₽"

        def item_price(item: AdminOrderPrintItemResponse) -> str:
            if item.price is None or item.final_price is None:
                return ""
            return f'<div class="price">Цена {money(item.price)} · Сумма {money(item.final_price)}</div>'

        breakdown = "".join(
            f"<div class=\"meta\">{label} {money(amount)}</div>"
            for label, amount in (
                ("Товары", data.subtotal),
                ("Скидка", -data.discount_amount),
                ("Промокод", -data.promo_discount_amount),
                ("Оплата бонусами", -data.points_spent),
                ("Доставка", data.delivery_price),
            ) if amount
        )
        has_item_comments = any(item.comment for item in data.items)
        comment_header = "<th>Комментарий</th>" if has_item_comments else ""
        items_html = "\n".join(
            "<tr>"
            f"<td>{escape(item.name)}"
            + (f'<div class="price">Арт. {escape(item.article)}</div>' if item.article else "")
            + f"{item_price(item)}</td>"
            f"<td>{escape(format(item.quantity.normalize(), 'f').replace('.', ','))}</td>"
            f"<td>{escape(item.unit)}</td>"
            + (f"<td>{escape(item.comment or '')}</td>" if has_item_comments else "")
            + "</tr>"
            for item in data.items
        )
        return (
            "<!doctype html>"
            "<html lang=\"ru\"><head><meta charset=\"utf-8\">"
            "<meta name=\"viewport\" content=\"width=device-width, initial-scale=1\">"
            f"<title>Заказ {escape(data.order_number)}</title>"
            "<style>"
            "html{color-scheme:light;background:#fff;}"
            "body{font-family:Arial,sans-serif;color:#111;margin:24px;}"
            "h1{font-size:22px;margin:0 0 16px;}"
            "table{width:100%;border-collapse:collapse;margin-top:16px;}"
            "th,td{border:1px solid #ccc;padding:8px;text-align:left;overflow-wrap:anywhere;}"
            "th:nth-child(2),td:nth-child(2),th:nth-child(3),td:nth-child(3){white-space:nowrap;overflow-wrap:normal;width:1%;}"
            ".meta{margin:4px 0;overflow-wrap:anywhere;}"
            ".price{font-size:13px;margin-top:4px;color:#444;}"
            "tr,.totals{break-inside:avoid;}"
            ".totals{margin-top:16px;text-align:right;}"
            "@media screen and (max-width:480px){body{margin:10px;}th,td{padding:5px;}}"
            "</style></head><body><main>"
            f"<h1>Заказ {escape(data.order_number)}</h1>"
            f"<div class=\"meta\">Дата оформления (МСК): {escape(created_at.strftime('%d.%m.%Y %H:%M'))}</div>"
            f"<div class=\"meta\">Дата получения: {escape(delivery_date)}</div>"
            f"<div class=\"meta\">Время получения: {escape(slot_label)}</div>"
            f"<div class=\"meta\">Клиент: {escape(data.customer_name)}</div>"
            f"<div class=\"meta\">Телефон: {escape(data.customer_phone)}</div>"
            f"<div class=\"meta\">Получение: {escape(delivery_type)}</div>"
            f"<div class=\"meta\">Адрес: {escape(data.address or '')}</div>"
            f"<div class=\"meta\">Комментарий: {escape(data.comment or '')}</div>"
            "<table><thead><tr><th>Товар</th><th>Кол-во</th><th>Ед.</th>"
            f"{comment_header}</tr></thead>"
            f"<tbody>{items_html}</tbody></table>"
            f'<div class="totals">{breakdown}<strong>Итого: {money(data.final_price)}</strong></div>'
            "</main></body></html>"
        )

    def _format_address(self, *, address, pickup_point, delivery_type: str) -> str | None:
        if delivery_type == "delivery" and address is not None:
            parts = [address.city, address.street, address.house]
            if getattr(address, "building", None):
                parts.append(f"корп. {address.building}")
            result = ", ".join(part for part in parts if part)
            if getattr(address, "apartment", None):
                result = f"{result}, кв. {address.apartment}"
            for field, label in [("entrance", "подъезд"), ("floor", "этаж"), ("intercom", "домофон")]:
                if value := getattr(address, field, None):
                    result = f"{result}, {label} {value}"
            if getattr(address, "comment", None):
                result = f"{result}. {address.comment}"
            return result
        if delivery_type == "pickup" and pickup_point is not None:
            return ", ".join(part for part in [pickup_point.city, pickup_point.address] if part)
        return None
