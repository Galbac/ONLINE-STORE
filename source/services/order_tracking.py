from sqlalchemy.ext.asyncio import AsyncSession

from source.config.settings import settings
from source.utils.order import RESERVED_PAYMENT_STATUSES, is_order_cancel_allowed

from source.db.models.order import Order
from source.db.models.user import User
from source.repositories.order import OrderRepository
from source.repositories.order_status_history import OrderStatusHistoryRepository
from source.services.admin_auth import PermissionService
from source.schemas.pydantic.order_tracking import OrderTrackingResponse, OrderTrackingStep


class OrderTrackingService:
    async def get_tracking(
        self,
        *,
        session: AsyncSession,
        order_repository: OrderRepository,
        order_status_history_repository: OrderStatusHistoryRepository,
        user: User,
        order_id: int,
    ) -> OrderTrackingResponse | None:
        order = await order_repository.get_by_id(session=session, order_id=order_id)
        if order is None:
            return None

        store_id = getattr(user, "assigned_pickup_point_id", None)
        if order.user_id != user.id and (
            "admin:orders:read" not in PermissionService().get_user_permissions(role=user.role)
            or (store_id is not None and order.fulfilling_store_id != store_id)
        ):
            return None

        history = await order_status_history_repository.get_by_order_id(session=session, order_id=order_id)
        is_cancelled = order.status in {"cancelled", "canceled"}
        is_pickup = order.delivery_type == "pickup"
        aliases = {
            "new": "created", "pending": "created",
            "paid": "confirmed",
            "in_progress": "assembling", "processing": "assembling", "in_delivery": "delivering",
            "done": "completed" if is_pickup else "delivered",
        }
        aliases.update({"delivered": "completed"} if is_pickup else {"completed": "delivered"})
        history_map = {aliases.get(h.status, h.status): h.created_date for h in history}
        all_steps = [
            ("created", "Заказ оформлен", "Мы получили ваш заказ и проверяем позиции"),
            ("confirmed", "Подтвержден", "Заказ подтвержден и отправлен на сборку"),
            ("assembling", "Сборка заказа", "Сборщик комплектует заказ"),
        ]
        if order.status == "pending_payment":
            if order.payment_status in RESERVED_PAYMENT_STATUSES:
                all_steps.insert(1, ("pending_payment", "Сумма зарезервирована", "Повторная оплата не нужна"))
            else:
                all_steps.insert(1, ("pending_payment", "Ожидает оплаты", "Завершите оплату заказа"))
        elif order.status == "awaiting_confirmation":
            all_steps.insert(1, ("awaiting_confirmation", "Ожидает подтверждения", "Магазин проверяет заказ"))
        all_steps += [
            ("assembled", "Собран", "Готовим заказ к выдаче. Дождитесь сообщения о готовности"),
            ("ready_for_pickup", "Готов к выдаче", "Заказ можно забрать в выбранном магазине"),
            ("completed", "Получен", "Заказ выдан покупателю"),
        ] if is_pickup else [
            ("assembled", "Собран", "Заказ готов к передаче курьеру"),
            ("delivering", "Курьер в пути", "Заказ передан в доставку"),
            ("delivered", "Доставлен", "Заказ вручен покупателю"),
        ]
        status_indices = {step[0]: i for i, step in enumerate(all_steps)}
        current_idx = status_indices.get(aliases.get(order.status, order.status), 0)

        steps: list[OrderTrackingStep] = []
        if is_cancelled:
            cancelled_title = {
                "admin": "Магазин отменил заказ",
                "customer": "Вы отменили заказ" if order.user_id == user.id else "Покупатель отменил заказ",
            }.get(getattr(order, "cancelled_by", None), "Заказ отменён")
            steps.append(
                OrderTrackingStep(
                    step_key="created",
                    title="Заказ оформлен",
                    description="Заказ был создан",
                    timestamp=order.created_date,
                    is_completed=True,
                    is_current=False,
                )
            )
            steps.append(
                OrderTrackingStep(
                    step_key="cancelled",
                    title=cancelled_title,
                    description=order.cancel_reason or "Причина не указана",
                    timestamp=order.cancelled_at or order.updated_date,
                    is_completed=True,
                    is_current=True,
                )
            )
        else:
            for i, (key, title, desc) in enumerate(all_steps):
                is_completed = i <= current_idx
                is_current = i == current_idx
                step_timestamp = order.created_date if key == "created" else history_map.get(key)

                steps.append(
                    OrderTrackingStep(
                        step_key=key,
                        title=title,
                        description=desc,
                        timestamp=step_timestamp,
                        is_completed=is_completed,
                        is_current=is_current,
                    )
                )

        est_delivery = None

        return OrderTrackingResponse(
            order_id=order.id,
            order_number=order.order_number,
            current_status=order.status,
            cancel_allowed_by_status=not is_cancelled and is_order_cancel_allowed(
                status=order.status, allowed_statuses=settings.orders.cancel_allowed_statuses,
            ),
            payment_status=order.payment_status or "pending",
            delivery_type=order.delivery_type,
            steps=steps,
            estimated_delivery=est_delivery,
        )
