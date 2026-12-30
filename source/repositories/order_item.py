from sqlalchemy import select, func, or_
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import joinedload

from source.db.models.order import Order
from source.db.models.order_item import OrderItem
from source.db.models.product import Product
from source.repositories.order import ACTIVE_ORDER_STATUSES


class OrderItemRepository:
    async def get_unmirrored_reservations(self, *, session, product_ids, store_id, snapshot_at):
        statement = (
            select(OrderItem.product_id, func.sum(OrderItem.quantity))
            .join(Order, Order.id == OrderItem.order_id)
            .where(
                OrderItem.product_id.in_(product_ids),
                func.coalesce(Order.fulfilling_store_id, Order.pickup_point_id) == store_id,
                Order.status.notin_(("draft", "cancelled", "canceled")),
                or_(Order.external_1c_id.is_(None), Order.last_sync_at.is_(None), Order.last_sync_at >= snapshot_at),
            )
            .group_by(OrderItem.product_id)
        )
        return dict((await session.execute(statement)).all())

    async def bulk_create(self, *, session: AsyncSession, items: list[dict]) -> list[OrderItem]:
        order_items = [OrderItem(**item) for item in items]
        session.add_all(order_items)
        await session.flush()
        return order_items

    async def get_by_order_id(
        self,
        *,
        session: AsyncSession,
        order_id: int,
        include_product: bool = False,
    ) -> list[OrderItem]:
        statement = select(OrderItem).where(OrderItem.order_id == order_id)
        if include_product:
            statement = statement.options(
                joinedload(OrderItem.product).load_only(Product.article, Product.preview_image_url),
            ).order_by(OrderItem.id)
        result = await session.execute(statement)
        return list(result.scalars().all())

    async def get_by_order_ids(
        self,
        *,
        session: AsyncSession,
        order_ids: list[int],
    ) -> list[OrderItem]:
        if not order_ids:
            return []
        result = await session.execute(select(OrderItem).where(OrderItem.order_id.in_(order_ids)))
        return list(result.scalars().all())

    async def exists_active_order_by_product_id(
        self,
        *,
        session: AsyncSession,
        product_id: int,
    ) -> bool:
        result = await session.execute(
            select(OrderItem.id)
            .join(Order, Order.id == OrderItem.order_id)
            .where(
                OrderItem.product_id == product_id,
                Order.status.in_(ACTIVE_ORDER_STATUSES),
            )
            .limit(1),
        )
        return result.scalar_one_or_none() is not None

    async def user_has_purchased_product(
        self,
        *,
        session: AsyncSession,
        user_id: int,
        product_id: int,
    ) -> bool:
        result = await session.execute(
            select(OrderItem.id)
            .join(Order, Order.id == OrderItem.order_id)
            .where(
                Order.user_id == user_id,
                OrderItem.product_id == product_id,
                Order.status.in_(("delivered", "completed")),
            )
            .limit(1),
        )
        return result.scalar_one_or_none() is not None
