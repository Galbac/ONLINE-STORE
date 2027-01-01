import hashlib
from datetime import date, datetime, time
from decimal import Decimal
from types import SimpleNamespace

from sqlalchemy import cast, Date, desc, func, or_, select, String, text
from sqlalchemy.ext.asyncio import AsyncSession

from source.utils.schedule import preorder_label
from source.config.settings import settings
from source.db.models.order import Order
from source.db.models.order_item import OrderItem
from source.db.models.product import Product
from source.db.models.payment import Payment
from source.db.models.pickup_point import PickupPoint
from source.db.models.refund import Refund
from source.schemas.pydantic.order import AdminOrderFilters, AdminOrderListItemResponse, AdminOrderListQueryParams, OrderMyListQueryParams, OrderShortResponse
from source.schemas.pydantic.admin_dashboard import AdminRecentOrderResponse, AdminSalesQueryParams, AdminSalesResponse, AdminSalesSeriesItem
from source.schemas.pydantic.profile import ProfileOrderListQueryParams, ProfileOrderShortResponse
from source.schemas.pydantic.user import AdminUserOrdersQueryParams
from source.utils.search import text_matches


PROFILE_ORDER_STATUS_GROUPS = {
    "pending_payment": ("pending_payment",),
    "new": ("new", "created", "pending", "pending_payment"),
    "processing": (
        "processing", "in_progress", "paid", "assembling", "assembled", "ready_for_pickup",
        "confirmed", "awaiting_confirmation", "in_delivery", "delivering",
    ),
    "completed": ("delivered", "completed", "done"),
    "cancelled": ("cancelled", "canceled"),
}

ACTIVE_ORDER_STATUSES = (
    *PROFILE_ORDER_STATUS_GROUPS["new"],
    *PROFILE_ORDER_STATUS_GROUPS["processing"],
)
ASSEMBLY_ORDER_STATUSES = ("paid", "confirmed", "assembling")
COURIER_ORDER_STATUSES = ("assembled", "delivering", "in_delivery")
CAPTURED_ORDER_PAYMENT_STATUSES = ("paid", "refunded", "partial_refunded")
PENDING_1C_SYNC_STATUSES = ("pending", "pending_update", "pending_status_update", "pending_cancel")
EXCLUDED_1C_ORDER_STATUSES = ("draft", "pending_payment")


def successful_refunds_by_order(*, user_ids: list[int] | None = None):
    # После взвешивания в заказе уже новый итог. Исходное списание одно,
    # даже если у платежа несколько успешных возвратов.
    statement = select(
        Payment.order_id.label("order_id"),
        func.sum(Refund.amount).label("refund_amount"),
        func.max(Payment.amount).filter(
            Payment.status.in_((*CAPTURED_ORDER_PAYMENT_STATUSES, "succeeded")),
        ).label("captured_amount"),
    ).select_from(Refund).join(Payment, Payment.id == Refund.payment_id).where(Refund.status == "succeeded")
    if user_ids is not None:
        statement = statement.join(Order, Order.id == Payment.order_id).where(Order.user_id.in_(user_ids))
    return statement.group_by(Payment.order_id).subquery()


class OrderRepository:
    async def get_by_submission_key(
        self, *, session: AsyncSession, user_id: int, key: str,
    ) -> Order | None:
        # Дождаться фиксации уже отправленного заказа, прежде чем проверять его наличие.
        lock_key = int.from_bytes(
            hashlib.sha256(f"order:{user_id}:{key}".encode()).digest()[:8],
            "big",
            signed=True,
        )
        await session.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": lock_key})
        return await session.scalar(
            select(Order).where(Order.user_id == user_id, Order.idempotency_key == key)
        )

    async def create(self, *, session: AsyncSession, **data) -> Order:
        order = Order(**data)
        session.add(order)
        await session.flush()
        await session.refresh(order)
        return order

    async def get_by_id(
        self,
        *,
        session: AsyncSession,
        order_id: int,
        for_update: bool = False,
    ) -> Order | None:
        statement = select(Order).where(Order.id == order_id)
        if for_update:
            statement = statement.with_for_update().execution_options(populate_existing=True)
        result = await session.execute(statement)
        return result.scalar_one_or_none()

    async def get_pending_sync(
        self,
        *,
        session: AsyncSession,
        limit: int,
        sync_status: str | None = None,
    ) -> list[Order]:
        sync_statuses = (sync_status,) if sync_status is not None else PENDING_1C_SYNC_STATUSES
        result = await session.execute(
            select(Order)
            .where(
                Order.sync_status.in_(sync_statuses),
                Order.status.notin_(EXCLUDED_1C_ORDER_STATUSES),
            )
            .order_by(Order.created_date.asc(), Order.id.asc())
            .limit(limit),
        )
        return list(result.scalars().all())

    async def get_error_sync(
        self,
        *,
        session: AsyncSession,
        limit: int,
    ) -> list[Order]:
        return await self.get_pending_sync(session=session, limit=limit, sync_status="error")

    async def exists_active_by_delivery_zone_id(
        self,
        *,
        session: AsyncSession,
        delivery_zone_id: int,
    ) -> bool:
        result = await session.execute(
            select(Order.id)
            .where(
                Order.delivery_zone_id == delivery_zone_id,
                Order.status.in_(ACTIVE_ORDER_STATUSES),
            )
            .limit(1),
        )
        return result.scalar_one_or_none() is not None

    async def exists_active_by_pickup_point_id(
        self,
        *,
        session: AsyncSession,
        pickup_point_id: int,
    ) -> bool:
        result = await session.execute(
            select(Order.id)
            .where(
                Order.pickup_point_id == pickup_point_id,
                Order.status.in_(ACTIVE_ORDER_STATUSES),
            )
            .limit(1),
        )
        return result.scalar_one_or_none() is not None

    async def admin_get_by_id(
        self,
        *,
        session: AsyncSession,
        order_id: int,
        for_update: bool = False,
    ) -> Order | None:
        return await self.get_by_id(session=session, order_id=order_id, for_update=for_update)

    async def get_dashboard_stats(self, *, session: AsyncSession, store_id: int | None = None):
        today = datetime.now(settings.tz).date()
        today_from = datetime.combine(today, time.min, tzinfo=settings.tz)
        today_to = datetime.combine(today, time.max, tzinfo=settings.tz)
        refunds = successful_refunds_by_order()
        result = await session.execute(
            select(
                func.count(Order.id).filter(Order.created_date.between(today_from, today_to)),
                func.count(Order.id).filter(Order.status == "new"),
                func.count(Order.id).filter(Order.status.in_(ASSEMBLY_ORDER_STATUSES)),
                func.count(Order.id).filter(Order.delivery_type == "delivery", Order.status.in_(COURIER_ORDER_STATUSES)),
                func.count(Order.id).filter(
                    Order.created_date.between(today_from, today_to),
                    Order.payment_status.in_(CAPTURED_ORDER_PAYMENT_STATUSES),
                ),
                func.coalesce(
                    func.sum(func.coalesce(refunds.c.captured_amount, Order.final_price)).filter(
                        Order.created_date.between(today_from, today_to),
                        Order.payment_status.in_(CAPTURED_ORDER_PAYMENT_STATUSES),
                    ),
                    0,
                ),
                select(PickupPoint.address).where(PickupPoint.id == store_id).scalar_subquery()
                if store_id is not None else None,
            ).select_from(Order).outerjoin(refunds, refunds.c.order_id == Order.id)
            .where(Order.fulfilling_store_id == store_id if store_id is not None else True),
        )
        today_count, new_count, assembly_count, courier_count, paid_today_count, sales_today_amount, address = result.one()
        return SimpleNamespace(
            business_date=today,
            store_address=address,
            today_count=int(today_count),
            new_count=int(new_count),
            assembly_count=int(assembly_count),
            courier_count=int(courier_count),
            paid_today_count=int(paid_today_count),
            sales_today_amount=Decimal(str(sales_today_amount)),
        )

    async def get_dashboard_recent_orders(
        self,
        *,
        session: AsyncSession,
        limit: int = 5,
        store_id: int | None = None,
    ) -> list[AdminRecentOrderResponse]:
        result = await session.execute(
            select(Order)
            .where(Order.fulfilling_store_id == store_id if store_id is not None else True)
            .order_by(desc(Order.created_date), desc(Order.id))
            .limit(limit),
        )
        return [
            AdminRecentOrderResponse(
                id=order.id,
                order_number=order.order_number,
                status=order.status,
                final_price=order.final_price,
                created_at=order.created_date,
            )
            for order in result.scalars().all()
        ]

    async def get_sales_stats(
        self,
        *,
        session: AsyncSession,
        query: AdminSalesQueryParams,
        store_id: int | None = None,
    ) -> AdminSalesResponse:
        refunds = successful_refunds_by_order()
        period_expression = cast(func.date_trunc(query.group_by, func.timezone("Europe/Moscow", Order.created_date)), Date)
        statement = (
            select(
                period_expression.label("period"),
                func.coalesce(func.sum(func.coalesce(refunds.c.captured_amount, Order.final_price)), 0),
                func.count(Order.id),
            )
            .select_from(Order)
            .outerjoin(refunds, refunds.c.order_id == Order.id)
            .where(
                Order.fulfilling_store_id == store_id if store_id is not None else True,
                Order.created_date >= datetime.combine(query.date_from, time.min, tzinfo=settings.tz),
                Order.created_date <= datetime.combine(query.date_to, time.max, tzinfo=settings.tz),
                Order.payment_status.in_(CAPTURED_ORDER_PAYMENT_STATUSES),
            )
            .group_by(period_expression)
            .order_by(period_expression.asc())
        )
        result = await session.execute(statement)
        series = [
            AdminSalesSeriesItem(
                date=period,
                amount=Decimal(str(amount)),
                orders_count=int(orders_count),
            )
            for period, amount, orders_count in result.all()
        ]
        total_amount = sum((item.amount for item in series), Decimal("0.00"))
        orders_count = sum(item.orders_count for item in series)
        average_order_value = (total_amount / orders_count).quantize(Decimal("0.01")) if orders_count else Decimal("0.00")
        return AdminSalesResponse(
            date_from=query.date_from,
            date_to=query.date_to,
            group_by=query.group_by,
            total_amount=total_amount,
            orders_count=orders_count,
            average_order_value=average_order_value,
            series=series,
        )

    async def get_status_by_id(self, *, session: AsyncSession, order_id: int) -> Order | None:
        result = await session.execute(select(Order).where(Order.id == order_id))
        return result.scalar_one_or_none()

    async def update_status(self, *, session: AsyncSession, order: Order, status: str, sync_status: str | None = None) -> Order:
        order.status = status
        if sync_status is not None:
            order.sync_status = sync_status
        session.add(order)
        await session.flush()
        await session.refresh(order)
        return order

    async def update_allowed_fields(self, *, session: AsyncSession, order: Order, data: dict) -> Order:
        for field, value in data.items():
            setattr(order, field, value)
        session.add(order)
        await session.flush()
        await session.refresh(order)
        return order

    async def update_sync_status(
        self,
        *,
        session: AsyncSession,
        order: Order,
        sync_status: str,
        external_1c_id: str | None = None,
        sync_error: str | None = None,
        sync_error_code: str | None = None,
        last_sync_at=None,
    ) -> Order:
        order.sync_status = sync_status
        order.external_1c_id = external_1c_id
        order.sync_error = sync_error
        order.sync_error_code = sync_error_code
        order.last_sync_at = last_sync_at
        session.add(order)
        await session.flush()
        await session.refresh(order)
        return order

    async def update_sync_success(
        self,
        *,
        session: AsyncSession,
        order: Order,
        external_1c_id: str | None,
        last_sync_at,
        sync_status: str = "synced",
    ) -> Order:
        return await self.update_sync_status(
            session=session,
            order=order,
            sync_status=sync_status,
            external_1c_id=external_1c_id,
            sync_error=None,
            last_sync_at=last_sync_at,
        )

    async def update_sync_error(
        self,
        *,
        session: AsyncSession,
        order: Order,
        sync_error: str,
        sync_error_code: str | None,
        last_sync_at,
    ) -> Order:
        return await self.update_sync_status(
            session=session,
            order=order,
            sync_status="error",
            external_1c_id=order.external_1c_id,
            sync_error=sync_error,
            sync_error_code=sync_error_code,
            last_sync_at=last_sync_at,
        )

    async def update_payment_status(self, *, session: AsyncSession, order: Order, payment_status: str) -> Order:
        order.payment_status = payment_status
        session.add(order)
        await session.flush()
        await session.refresh(order)
        return order

    async def get_status_counts_by_user_id(self, *, session: AsyncSession, user_id: int) -> dict[str, int]:
        result = await session.execute(
            select(Order.status, func.count(Order.id)).where(Order.user_id == user_id).group_by(Order.status),
        )
        return {status: int(count) for status, count in result.all()}

    async def count_by_user_id(
        self,
        *,
        session: AsyncSession,
        user_id: int,
        query: ProfileOrderListQueryParams | OrderMyListQueryParams | AdminUserOrdersQueryParams | None = None,
        store_id: int | None = None,
    ) -> int:
        statement = select(func.count(Order.id)).where(Order.user_id == user_id)
        statement = self._apply_filters(statement, query=query)
        if store_id is not None:
            statement = statement.where(Order.fulfilling_store_id == store_id)
        result = await session.execute(statement)
        return int(result.scalar_one())

    @classmethod
    def admin_list_statement(cls, *, query: AdminOrderFilters, store_id: int | None):
        statement = cls._apply_admin_filters(select(Order), query=query, store_id=store_id)
        return statement.order_by(desc(Order.created_date), Order.id.desc())

    async def admin_get_list(
        self,
        *,
        session: AsyncSession,
        query: AdminOrderListQueryParams,
        store_id: int | None = None,
    ) -> list[AdminOrderListItemResponse]:
        statement = self.admin_list_statement(query=query, store_id=store_id)
        result = await session.execute(statement.limit(query.limit).offset(query.offset))
        return [self._build_admin_order_response(order) for order in result.scalars().all()]

    async def admin_count(
        self, *, session: AsyncSession, query: AdminOrderListQueryParams, store_id: int | None = None,
    ) -> int:
        statement = self._apply_admin_filters(select(Order.id), query=query, store_id=store_id)
        statement = statement.subquery()
        result = await session.execute(select(func.count()).select_from(statement))
        return int(result.scalar_one())

    async def get_user_stats_grouped(
        self,
        *,
        session: AsyncSession,
        user_ids: list[int],
    ) -> dict[int, SimpleNamespace]:
        if not user_ids:
            return {}
        refunds = successful_refunds_by_order(user_ids=user_ids)
        gross = func.coalesce(refunds.c.captured_amount, Order.final_price)
        captured = Order.payment_status.in_(CAPTURED_ORDER_PAYMENT_STATUSES)
        result = await session.execute(
            select(
                Order.user_id,
                func.count(Order.id),
                func.count(Order.id).filter(Order.status.not_in(PROFILE_ORDER_STATUS_GROUPS["cancelled"])),
                func.count(Order.id).filter(captured),
                func.coalesce(func.sum(gross).filter(captured), 0),
                func.coalesce(
                    func.sum(gross - func.coalesce(refunds.c.refund_amount, 0)).filter(captured),
                    0,
                ),
            )
            .outerjoin(refunds, refunds.c.order_id == Order.id)
            .where(Order.user_id.in_(user_ids))
            .group_by(Order.user_id),
        )
        return {
            int(user_id): SimpleNamespace(
                all_orders_count=int(all_count),
                orders_count=int(orders_count),
                paid_orders_count=int(paid_count),
                average_order_value=(
                    (gross / paid_count).quantize(Decimal("0.01")) if paid_count else Decimal("0.00")
                ),
                total_spent=Decimal(str(total_spent)),
            )
            for user_id, all_count, orders_count, paid_count, gross, total_spent in result.all()
        }

    async def get_user_stats(
        self,
        *,
        session: AsyncSession,
        user_id: int,
    ) -> SimpleNamespace:
        stats = await self.get_user_stats_grouped(session=session, user_ids=[user_id])
        return stats.get(user_id) or SimpleNamespace(
            all_orders_count=0,
            orders_count=0,
            paid_orders_count=0,
            average_order_value=Decimal("0.00"),
            total_spent=Decimal("0.00"),
        )

    async def get_by_user_id(
        self,
        *,
        session: AsyncSession,
        user_id: int,
        query: ProfileOrderListQueryParams | OrderMyListQueryParams | AdminUserOrdersQueryParams,
        store_id: int | None = None,
    ) -> list[ProfileOrderShortResponse | OrderShortResponse]:
        statement = select(Order).where(Order.user_id == user_id)
        statement = self._apply_filters(statement, query=query)
        if store_id is not None:
            statement = statement.where(Order.fulfilling_store_id == store_id)
        statement = statement.order_by(desc(Order.created_date), desc(Order.id)).limit(query.limit).offset(query.offset)
        result = await session.execute(statement)
        if isinstance(query, OrderMyListQueryParams):
            orders = [self._build_my_order_response(order) for order in result.scalars().all()]
            if orders:
                await self._add_previews(session=session, orders=orders)
            return orders
        return [self._build_order_response(order) for order in result.scalars().all()]

    async def _add_previews(self, *, session: AsyncSession, orders: list[OrderShortResponse]) -> None:
        page = {order.id: order for order in orders}
        ranked = (
            select(
                OrderItem.order_id,
                Product.preview_image_url,
                func.row_number().over(partition_by=OrderItem.order_id, order_by=OrderItem.id).label("position"),
            )
            .join(Product, Product.id == OrderItem.product_id)
            .where(OrderItem.order_id.in_(list(page)), Product.preview_image_url.is_not(None),
                   Product.preview_image_url != "", Product.is_deleted.is_(False))
            .subquery()
        )
        previews = await session.execute(
            select(ranked.c.order_id, ranked.c.preview_image_url)
            .where(ranked.c.position <= 4)
            .order_by(ranked.c.order_id, ranked.c.position)
        )
        for order_id, url in previews:
            page[order_id].preview_images.append(url)

    async def get_recent_by_user_id(
        self,
        *,
        session: AsyncSession,
        user_id: int,
        limit: int = 5,
    ) -> list[ProfileOrderShortResponse]:
        statement = (
            select(Order)
            .where(Order.user_id == user_id)
            .order_by(desc(Order.created_date))
            .limit(limit)
        )
        result = await session.execute(statement)
        return [self._build_order_response(order) for order in result.scalars().all()]

    async def get_active_by_user_id(
        self,
        *,
        session: AsyncSession,
        user_id: int,
    ) -> ProfileOrderShortResponse | None:
        result = await session.execute(
            select(Order)
            .where(
                Order.user_id == user_id,
                Order.status.in_(ACTIVE_ORDER_STATUSES),
            )
            .order_by(desc(Order.created_date))
            .limit(1),
        )
        order = result.scalar_one_or_none()
        return self._build_order_response(order) if order is not None else None

    async def has_active_orders_by_address_id(
        self,
        *,
        session: AsyncSession,
        address_id: int,
    ) -> bool:
        result = await session.execute(
            select(Order.id)
            .where(
                Order.address_id == address_id,
                Order.status.in_(ACTIVE_ORDER_STATUSES),
            )
            .limit(1),
        )
        return result.scalar_one_or_none() is not None

    async def counts_by_time_slot(
        self, *, session: AsyncSession, delivery_date: date, slot_ids: list[int],
        delivery_type: str, pickup_point_id: int | None = None,
    ) -> dict[int, int]:
        if not slot_ids:
            return {}
        statement = select(Order.delivery_time_slot_id, func.count(Order.id)).where(
            Order.delivery_date == delivery_date,
            Order.delivery_time_slot_id.in_(slot_ids),
            Order.delivery_type == delivery_type,
            Order.status.in_(ACTIVE_ORDER_STATUSES),
        ).group_by(Order.delivery_time_slot_id)
        if pickup_point_id is not None:
            statement = statement.where(Order.pickup_point_id == pickup_point_id)
        result = await session.execute(statement)
        return dict(result.all())

    async def count_orders_by_time_slot(
        self,
        *,
        session: AsyncSession,
        delivery_date: date,
        delivery_time_slot_id: int,
        delivery_type: str,
        pickup_point_id: int | None = None,
    ) -> int:
        statement = select(func.count(Order.id)).where(
            Order.delivery_date == delivery_date,
            Order.delivery_time_slot_id == delivery_time_slot_id,
            Order.delivery_type == delivery_type,
            Order.status.in_(ACTIVE_ORDER_STATUSES),
        )
        if pickup_point_id is not None:
            statement = statement.where(Order.pickup_point_id == pickup_point_id)
        result = await session.execute(statement)
        return int(result.scalar_one())

    def _apply_filters(self, statement, *, query: ProfileOrderListQueryParams | OrderMyListQueryParams | AdminUserOrdersQueryParams | None):
        if query is None:
            return statement
        search = getattr(query, "q", None)
        if search:
            statement = statement.where(or_(
                func.lower(Order.order_number).contains(search.lower(), autoescape=True),
                cast(Order.id, String).contains(search, autoescape=True),
            ))
        status_group = getattr(query, "status_group", None)
        if status_group:
            statement = statement.where(Order.status.in_(PROFILE_ORDER_STATUS_GROUPS[status_group]))
        if query.status is not None:
            statement = statement.where(Order.status == query.status)
        if query.payment_status is not None:
            statement = statement.where(Order.payment_status == query.payment_status)
        delivery_type = getattr(query, "delivery_type", None)
        if delivery_type is not None:
            statement = statement.where(Order.delivery_type == delivery_type)
        if query.date_from is not None:
            statement = statement.where(Order.created_date >= datetime.combine(query.date_from, time.min, tzinfo=settings.tz))
        if query.date_to is not None:
            statement = statement.where(Order.created_date <= datetime.combine(query.date_to, time.max, tzinfo=settings.tz))
        return statement

    @staticmethod
    def _apply_admin_filters(statement, *, query: AdminOrderFilters, store_id: int | None = None):
        if store_id is not None:
            statement = statement.where(Order.fulfilling_store_id == store_id)
        if query.q is not None:
            statement = statement.where(
                or_(
                    text_matches(Order.order_number, query.q),
                    text_matches(Order.customer_phone, query.q),
                    text_matches(Order.customer_email, query.q),
                    text_matches(Order.customer_name, query.q),
                ),
            )
        if query.status is not None:
            statement = statement.where(Order.status == query.status)
        if query.payment_status is not None:
            statement = statement.where(Order.payment_status == query.payment_status)
        if query.payment_method is not None:
            statement = statement.where(Order.payment_method == query.payment_method)
        if query.delivery_type is not None:
            statement = statement.where(Order.delivery_type == query.delivery_type)
        if query.sync_status is not None:
            statement = statement.where(Order.sync_status == query.sync_status)
        if query.date_from is not None:
            statement = statement.where(Order.created_date >= datetime.combine(query.date_from, time.min, tzinfo=settings.tz))
        if query.date_to is not None:
            statement = statement.where(Order.created_date <= datetime.combine(query.date_to, time.max, tzinfo=settings.tz))
        if query.min_amount is not None:
            statement = statement.where(Order.final_price >= query.min_amount)
        if query.max_amount is not None:
            statement = statement.where(Order.final_price <= query.max_amount)
        return statement

    def _build_order_response(self, order: Order) -> ProfileOrderShortResponse:
        return ProfileOrderShortResponse(
            id=order.id,
            order_number=order.order_number,
            status=order.status,
            payment_method=order.payment_method,
            payment_status=order.payment_status,
            delivery_type=order.delivery_type,
            final_price=order.final_price,
            items_count=order.items_count,
            created_at=order.created_date,
        )

    def _build_my_order_response(self, order: Order) -> OrderShortResponse:
        return OrderShortResponse(
            id=order.id,
            order_number=order.order_number,
            status=order.status,
            payment_method=order.payment_method,
            payment_status=order.payment_status,
            delivery_type=order.delivery_type,
            final_price=order.final_price,
            items_count=order.items_count,
            created_at=order.created_date,
        )

    def _build_admin_order_response(self, order: Order) -> AdminOrderListItemResponse:
        return AdminOrderListItemResponse(
            id=order.id,
            order_number=order.order_number,
            status=order.status,
            payment_method=order.payment_method,
            payment_status=order.payment_status,
            delivery_type=order.delivery_type,
            delivery_date=getattr(order, "delivery_date", None),
            delivery_time_slot_label=preorder_label(order),
            items_count=getattr(order, "items_count", None),
            customer_name=order.customer_name,
            customer_phone=order.customer_phone,
            final_price=order.final_price,
            sync_status=order.sync_status,
            created_at=order.created_date,
        )
