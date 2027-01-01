from datetime import datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from source.db.models.choises.enum import UserRole
from source.errors.auth import (
    AdminAuthAccessDeniedError,
    OneCIntegrationDisabledError,
    OneCSyncError,
    OrderCompletedCancellationError,
    OrderConfirmNotAllowedError,
    OrderFieldNotEditableError,
    OrderNotFoundError,
    OrderPrintFormatError,
    OrderAlreadySyncedError,
    OrderStatusTransitionError,
    OrderUpdateNotAllowedError,
)
from source.schemas.pydantic.order import (
    AdminOrderCancelRequest,
    AdminOrderConfirmRequest,
    AdminOrderListItemResponse,
    AdminOrderListQueryParams,
    AdminOrderListResponse,
    AdminOrderStatusUpdateRequest,
    AdminOrderSync1CRequest,
    AdminOrderUpdateRequest,
)
from source.services.admin_auth import PermissionService
from source.services.admin_order import AdminOrderService
from source.config.settings import settings
from source.services.admin_order_print import AdminOrderPrintService
from source.schemas.pydantic.one_c import OneCOrderPayloadResponse
from source.services.one_c import OneCOrderPayloadBuilder
from source.services.order_cache import OrderCacheService
from source.services.order_status import OrderStatusService
from source.services.product_cache import ProductCacheService
from source.services.stock import StockService


@pytest.fixture(autouse=True)
def configured_one_c_endpoint(monkeypatch):
    monkeypatch.setattr(settings.one_c, "api_url", "https://one-c.example.test")


class FakeRedisService:
    def __init__(self) -> None:
        self.values = {}
        self.ttls = {}
        self.deleted = []
        self.deleted_patterns = []

    async def get(self, key: str):
        return self.values.get(key)

    async def set(self, key: str, value: str, *, ttl_seconds: int | None = None) -> None:
        self.values[key] = value
        if ttl_seconds is not None:
            self.ttls[key] = ttl_seconds

    async def delete_by_pattern(self, pattern: str) -> None:
        self.deleted_patterns.append(pattern)
        self.values = {key: value for key, value in self.values.items() if not key.startswith(pattern.rstrip("*"))}

    async def delete(self, key: str) -> None:
        self.deleted.append(key)
        self.values.pop(key, None)


class FakeOrderRepository:
    def __init__(self, orders) -> None:
        self.orders = orders
        self.list_calls = 0
        self.count_calls = 0

    async def admin_get_list(self, *, session, query: AdminOrderListQueryParams):
        self.list_calls += 1
        orders = self._filter(query)
        orders.sort(key=lambda order: order.created_date, reverse=True)
        return [build_item(order) for order in orders[query.offset : query.offset + query.limit]]

    async def admin_count(self, *, session, query: AdminOrderListQueryParams) -> int:
        self.count_calls += 1
        return len(self._filter(query))

    async def admin_get_by_id(self, *, session, order_id: int, for_update: bool = False):
        self.list_calls += 1
        return next((order for order in self.orders if order.id == order_id), None)

    async def update_status(self, *, session, order, status: str, sync_status: str | None = None):
        order.status = status
        if sync_status is not None:
            order.sync_status = sync_status
        order.updated_date = datetime(2026, 5, 12, 11, 0, 0)
        return order

    async def update_allowed_fields(self, *, session, order, data: dict):
        for field, value in data.items():
            setattr(order, field, value)
        order.updated_date = datetime(2026, 5, 12, 11, 0, 0)
        return order

    async def update_sync_status(
        self,
        *,
        session,
        order,
        sync_status: str,
        external_1c_id=None,
        sync_error=None,
        last_sync_at=None,
    ):
        order.sync_status = sync_status
        order.external_1c_id = external_1c_id
        order.sync_error = sync_error
        order.last_sync_at = last_sync_at
        return order

    def _filter(self, query: AdminOrderListQueryParams):
        orders = list(self.orders)
        if query.q is not None:
            q = query.q.lower()
            orders = [
                order
                for order in orders
                if q in order.order_number.lower()
                or q in order.customer_phone.lower()
                or q in (order.customer_email or "").lower()
                or q in order.customer_name.lower()
            ]
        if query.status is not None:
            orders = [order for order in orders if order.status == query.status]
        if query.payment_status is not None:
            orders = [order for order in orders if order.payment_status == query.payment_status]
        if query.sync_status is not None:
            orders = [order for order in orders if order.sync_status == query.sync_status]
        return orders


def build_user(*, role=UserRole.ADMIN):
    return SimpleNamespace(id=1, role=role, is_active=True, is_deleted=False)


def build_order(
    *,
    order_id: int,
    order_number: str,
    status: str = "new",
    payment_status: str = "unpaid",
    customer_name: str = "Иван Иванов",
    customer_phone: str = "+79990000000",
    customer_email: str | None = "ivan@example.com",
    sync_status: str = "pending",
    created_date: datetime | None = None,
):
    return SimpleNamespace(
        id=order_id,
        order_number=order_number,
        status=status,
        payment_method="online",
        payment_status=payment_status,
        delivery_type="delivery",
        customer_name=customer_name,
        customer_phone=customer_phone,
        customer_email=customer_email,
        final_price=Decimal("3250.00"),
        sync_status=sync_status,
        external_1c_id=None,
        sync_error=None,
        last_sync_at=None,
        created_date=created_date or datetime(2026, 5, 12, 10, 0, 0) + timedelta(minutes=order_id),
        updated_date=datetime(2026, 5, 12, 10, 30, 0),
        address_id=10,
        pickup_point_id=None,
        delivery_date=None,
        delivery_time_slot_id=None,
        user_id=1,
        subtotal=Decimal("270.00"),
        discount_amount=Decimal("45.00"),
        promo_discount_amount=Decimal("100.00"),
        delivery_price=Decimal("250.00"),
        comment="Позвонить заранее",
        internal_comment=None,
        cancel_reason=None,
        cancelled_at=None,
        cancelled_by=None,
        cancelled_by_user_id=None,
    )


def build_item(order) -> AdminOrderListItemResponse:
    return AdminOrderListItemResponse(
        id=order.id,
        order_number=order.order_number,
        status=order.status,
        payment_method=order.payment_method,
        payment_status=order.payment_status,
        delivery_type=order.delivery_type,
        customer_name=order.customer_name,
        customer_phone=order.customer_phone,
        final_price=order.final_price,
        sync_status=order.sync_status,
        created_at=order.created_date,
    )


async def get_orders(*, orders=None, query=None, redis_service=None, role=UserRole.ADMIN, repository=None):
    repository = repository or FakeOrderRepository(orders or [])
    return await AdminOrderService().get_orders(
        session=None,
        redis_service=redis_service or FakeRedisService(),
        user=build_user(role=role),
        query=query or AdminOrderListQueryParams(),
        permission_service=PermissionService(),
        order_repository=repository,
        order_cache_service=OrderCacheService(),
    )


class FakeOrderItemRepository:
    def __init__(self, items=None) -> None:
        self.items = items or []

    async def get_by_order_id(self, *, session, order_id: int, include_product: bool = False):
        return self.items


class FakeAddressRepository:
    def __init__(self, address=None) -> None:
        self.address = address or SimpleNamespace(city="Москва", street="Тверская", house="10", building=None, apartment="15")

    async def get_by_id(self, *, session, address_id: int):
        return self.address


class FakePickupPointRepository:
    async def get_by_id(self, *, session, pickup_point_id: int):
        return SimpleNamespace(id=pickup_point_id, name="ПВЗ", city="Москва", address="Тверская, 10",
                               external_1c_id=f"warehouse-{pickup_point_id}")


class FakePaymentRepository:
    def __init__(self, payment=None) -> None:
        self.payment = payment

    async def get_by_order_id(self, *, session, order_id: int):
        return self.payment

    async def update_refund_status(self, *, session, payment, refund_status: str):
        payment.refund_status = refund_status
        return payment


class FakeProductRepository:
    def __init__(self, products=None) -> None:
        self.products = products if products is not None else [
            SimpleNamespace(
                id=55,
                name="Яблоки красные",
                is_active=True,
                is_deleted=False,
                is_available=True,
                stock_quantity=Decimal("10.0"),
            ),
        ]

    async def get_by_ids(self, *, session, product_ids: list[int], for_update: bool = False):
        product_ids_set = set(product_ids)
        return [product for product in self.products if product.id in product_ids_set]

    async def release_stock(self, *, session, products_by_id: dict, order_items: list):
        released_products = []
        for item in order_items:
            product = products_by_id.get(item.product_id)
            if product is None:
                continue
            product.stock_quantity += item.quantity
            released_products.append(product)
        return released_products


class FakeOrderStatusHistoryRepository:
    def __init__(self, items=None) -> None:
        self.items = items or []

    async def get_by_order_id(self, *, session, order_id: int):
        return self.items

    async def create(self, *, session, **data):
        history = SimpleNamespace(id=len(self.items) + 1, created_date=datetime(2026, 5, 12, 11), **data)
        self.items.append(history)
        return history


def build_order_item():
    return SimpleNamespace(
        id=1,
        product_id=55,
        product_name="Яблоки красные",
        quantity=Decimal("1.5"),
        unit="kg",
        price=Decimal("150.00"),
        final_price=Decimal("225.00"),
    )


def build_payment():
    return SimpleNamespace(
        id=5,
        order_id=101,
        amount=Decimal("375.00"),
        currency="RUB",
        status="paid",
        provider="yookassa",
        provider_payment_id="pay_1",
        paid_at=datetime(2026, 5, 12, 10, 5, 0),
        cancelled_at=None,
        refund_status=None,
    )


async def get_order_detail(*, session=None, orders=None, order_id: int = 101, redis_service=None, role=UserRole.ADMIN,
                           repository=None, time_slot=None, address=None, payment=None, reserved=Decimal("0")):
    repository = repository or FakeOrderRepository(orders or [build_order(order_id=order_id, order_number="ORD-000101")])
    return await AdminOrderService().get_order_detail(
        session=session,
        redis_service=redis_service or FakeRedisService(),
        user=build_user(role=role),
        order_id=order_id,
        permission_service=PermissionService(),
        order_repository=repository,
        order_item_repository=FakeOrderItemRepository([build_order_item()]),
        address_repository=FakeAddressRepository(address),
        pickup_point_repository=FakePickupPointRepository(),
        payment_repository=FakePaymentRepository(payment or build_payment()),
        refund_repository=SimpleNamespace(
            sum_refunded_by_payment_id=AsyncMock(return_value=reserved),
            history=AsyncMock(return_value=[{
                "id": 911, "amount": reserved, "created_at": datetime(2026, 5, 13),
                "status": "pending" if payment and payment.refund_status == "pending" else "succeeded",
            }] if reserved else []),
        ),
        order_status_history_repository=FakeOrderStatusHistoryRepository(),
        order_cache_service=OrderCacheService(),
        delivery_time_slot_repository=SimpleNamespace(get_by_id=AsyncMock(return_value=time_slot)),
    )


class FakeCommiter:
    def __init__(self) -> None:
        self.committed = False
        self.rolled_back = False

    async def commit(self) -> None:
        self.committed = True

    async def rollback(self) -> None:
        self.rolled_back = True


class FakeNotificationRepository:
    def __init__(self) -> None:
        self.notifications = []

    async def create(self, *, session, **data):
        notification = SimpleNamespace(id=len(self.notifications) + 1, **data)
        self.notifications.append(notification)
        return notification


class FakeNotificationService:
    def __init__(self) -> None:
        self.notified = False

    async def notify_order_status_changed(
        self,
        *,
        session,
        order,
        notification_repository,
        email_service,
        telegram_service,
    ) -> None:
        self.notified = True
        await notification_repository.create(
            session=session,
            user_id=order.user_id,
            type="order_status",
            title="Статус заказа изменён",
            message=order.status,
        )

    async def notify_order_confirmed(
        self,
        *,
        session,
        order,
        notification_repository,
        email_service,
        telegram_service,
    ) -> None:
        self.notified = True
        await notification_repository.create(
            session=session,
            user_id=order.user_id,
            type="order_status",
            title="Заказ подтверждён",
            message=order.status,
        )

    async def notify_order_cancelled(self, *, email_service, telegram_service, order, session, notice,
                                     web_push_service, push_subscription_repository) -> None:
        self.notice = notice
        self.notified = True


class FakeProfileCacheService:
    def __init__(self) -> None:
        self.summary_deleted = False
        self.orders_invalidated = False

    async def invalidate_orders(self, *, redis_service, user_id: int) -> None:
        self.orders_invalidated = True
        await redis_service.delete_by_pattern(f"profile:orders:{user_id}:*")

    async def delete_summary(self, *, redis_service, user_id: int) -> None:
        self.summary_deleted = True
        await redis_service.delete(f"profile:summary:{user_id}")


class FakeAdminAuditLogRepository:
    def __init__(self) -> None:
        self.logs = []

    async def create(self, *, session, **data):
        self.logs.append(data)
        return SimpleNamespace(id=len(self.logs), **data)


class FakePromoCodeUsageRepository:
    def __init__(self) -> None:
        self.cancelled_order_id = None
        self.confirmed_order_ids = []

    async def confirm_by_order_id(self, *, session, order_id: int) -> None:
        self.confirmed_order_ids.append(order_id)

    async def cancel_by_order_id(self, *, session, order_id: int) -> None:
        self.cancelled_order_id = order_id


class FakePromoCodeService:
    async def cancel_usage(self, *, promo_code_usage_repository, session, order_id: int) -> None:
        await promo_code_usage_repository.cancel_by_order_id(session=session, order_id=order_id)


class FakePaymentService:
    def __init__(self) -> None:
        self.refund_requested = False

    async def create_refund_request(self, *, order, session=None, payment_repository=None, **kwargs) -> None:
        self.refund_requested = True


class FakeOneCIntegrationService:
    def __init__(self, *, response=None, error: Exception | None = None) -> None:
        self.response = response or {"external_1c_id": "1c-doc-123"}
        self.error = error
        self.payloads = []

    async def mark_cancel_pending(self, *, order) -> None:
        order.sync_status = "pending_cancel"

    async def sync_order(self, *, payload: dict) -> dict:
        self.payloads.append(payload)
        if self.error is not None:
            raise self.error
        return self.response


class FakeIntegrationLogRepository:
    def __init__(self) -> None:
        self.logs = []

    async def create(self, *, session, **data):
        self.logs.append(data)
        return SimpleNamespace(id=len(self.logs), **data)


async def update_order_status(
    *,
    order=None,
    status: str = "assembling",
    notify_customer: bool = False,
    role=UserRole.ADMIN,
):
    redis_service = FakeRedisService()
    repository = FakeOrderRepository([] if order is None else [order])
    history_repository = FakeOrderStatusHistoryRepository()
    notification_repository = FakeNotificationRepository()
    notification_service = FakeNotificationService()
    profile_cache_service = FakeProfileCacheService()
    commiter = FakeCommiter()

    usages = FakePromoCodeUsageRepository()
    response = await AdminOrderService().update_status(
        session=None,
        promo_code_usage_repository=usages,
        commiter=commiter,
        redis_service=redis_service,
        user=build_user(role=role),
        order_id=101,
        data=AdminOrderStatusUpdateRequest(
            status=status,
            comment="Заказ передан в сборку",
            notify_customer=notify_customer,
        ),
        permission_service=PermissionService(),
        order_repository=repository,
        order_status_history_repository=history_repository,
        order_status_service=OrderStatusService(),
        notification_service=notification_service,
        notification_repository=notification_repository,
        email_service=SimpleNamespace(),
        telegram_service=SimpleNamespace(),
        order_cache_service=OrderCacheService(),
        profile_cache_service=profile_cache_service,
    )
    return SimpleNamespace(
        response=response,
        order=order,
        usages=usages,
        redis_service=redis_service,
        history_repository=history_repository,
        notification_repository=notification_repository,
        notification_service=notification_service,
        profile_cache_service=profile_cache_service,
        commiter=commiter,
    )


async def update_order(
    *,
    order=None,
    data: AdminOrderUpdateRequest | None = None,
    role=UserRole.ADMIN,
):
    redis_service = FakeRedisService()
    repository = FakeOrderRepository([] if order is None else [order])
    audit_repository = FakeAdminAuditLogRepository()
    profile_cache_service = FakeProfileCacheService()
    commiter = FakeCommiter()

    response = await AdminOrderService().update_order(
        session=None,
        commiter=commiter,
        redis_service=redis_service,
        user=build_user(role=role),
        order_id=101,
        data=data or AdminOrderUpdateRequest(comment="Новый комментарий"),
        permission_service=PermissionService(),
        order_repository=repository,
        admin_audit_log_repository=audit_repository,
        order_cache_service=OrderCacheService(),
        profile_cache_service=profile_cache_service,
    )
    return SimpleNamespace(
        response=response,
        order=order,
        redis_service=redis_service,
        audit_repository=audit_repository,
        profile_cache_service=profile_cache_service,
        commiter=commiter,
    )


async def confirm_order(
    *,
    order=None,
    role=UserRole.ADMIN,
    history_repository=None,
    notify_customer=True,
):
    redis_service = FakeRedisService()
    repository = FakeOrderRepository([] if order is None else [order])
    history_repository = history_repository or FakeOrderStatusHistoryRepository()
    notification_repository = FakeNotificationRepository()
    notification_service = FakeNotificationService()
    profile_cache_service = FakeProfileCacheService()
    commiter = FakeCommiter()

    response = await AdminOrderService().confirm_order(
        session=None,
        commiter=commiter,
        redis_service=redis_service,
        user=build_user(role=role),
        order_id=101,
        data=AdminOrderConfirmRequest(comment="Заказ подтверждён", notify_customer=notify_customer),
        permission_service=PermissionService(),
        order_repository=repository,
        order_item_repository=FakeOrderItemRepository([build_order_item()]),
        product_repository=FakeProductRepository(),
        order_status_history_repository=history_repository,
        stock_service=StockService(),
        notification_service=notification_service,
        notification_repository=notification_repository,
        email_service=SimpleNamespace(),
        telegram_service=SimpleNamespace(),
        order_cache_service=OrderCacheService(),
        profile_cache_service=profile_cache_service,
    )
    return SimpleNamespace(
        response=response,
        order=order,
        redis_service=redis_service,
        history_repository=history_repository,
        notification_repository=notification_repository,
        notification_service=notification_service,
        profile_cache_service=profile_cache_service,
        commiter=commiter,
    )


async def cancel_order(
    *,
    order=None,
    payment=None,
    product=None,
    release_stock: bool = True,
    role=UserRole.ADMIN,
    notify_customer=True,
):
    redis_service = FakeRedisService()
    repository = FakeOrderRepository([] if order is None else [order])
    history_repository = FakeOrderStatusHistoryRepository()
    notification_service = FakeNotificationService()
    profile_cache_service = FakeProfileCacheService()
    audit_repository = FakeAdminAuditLogRepository()
    promo_code_usage_repository = FakePromoCodeUsageRepository()
    payment_service = FakePaymentService()
    product = product or SimpleNamespace(
        id=55,
        slug="apples",
        name="Яблоки красные",
        is_active=True,
        is_deleted=False,
        is_available=True,
        stock_quantity=Decimal("10.0"),
    )
    commiter = FakeCommiter()

    response = await AdminOrderService().cancel_order(
        session=None,
        commiter=commiter,
        redis_service=redis_service,
        user=build_user(role=role),
        order_id=101,
        data=AdminOrderCancelRequest(
            reason="Нет товара на складе",
            notify_customer=notify_customer,
            release_stock=release_stock,
        ),
        permission_service=PermissionService(),
        order_repository=repository,
        order_item_repository=FakeOrderItemRepository([build_order_item()]),
        product_repository=FakeProductRepository([product]),
        promo_code_usage_repository=promo_code_usage_repository,
        payment_repository=FakePaymentRepository(payment),
        order_status_history_repository=history_repository,
        admin_audit_log_repository=audit_repository,
        stock_service=StockService(),
        promo_code_service=FakePromoCodeService(),
        payment_service=payment_service,
        one_c_integration_service=FakeOneCIntegrationService(),
        notification_service=notification_service,
        email_service=SimpleNamespace(),
        telegram_service=SimpleNamespace(),
        order_cache_service=OrderCacheService(),
        profile_cache_service=profile_cache_service,
        product_cache_service=ProductCacheService(),
    )
    return SimpleNamespace(
        response=response,
        order=order,
        payment=payment,
        product=product,
        redis_service=redis_service,
        history_repository=history_repository,
        notification_service=notification_service,
        profile_cache_service=profile_cache_service,
        audit_repository=audit_repository,
        promo_code_usage_repository=promo_code_usage_repository,
        payment_service=payment_service,
        commiter=commiter,
    )


async def sync_order_1c(
    *,
    order=None,
    force: bool = False,
    one_c_service=None,
    role=UserRole.ADMIN,
):
    redis_service = FakeRedisService()
    repository = FakeOrderRepository([] if order is None else [order])
    integration_log_repository = FakeIntegrationLogRepository()
    profile_cache_service = FakeProfileCacheService()
    commiter = FakeCommiter()
    one_c_service = one_c_service or FakeOneCIntegrationService()

    response = await AdminOrderService().sync_order_1c(
        session=None,
        commiter=commiter,
        redis_service=redis_service,
        user=build_user(role=role),
        order_id=101,
        data=AdminOrderSync1CRequest(force=force),
        permission_service=PermissionService(),
        order_repository=repository,
        order_item_repository=FakeOrderItemRepository([build_order_item()]),
        payment_repository=FakePaymentRepository(build_payment()),
        product_repository=FakeProductRepository([SimpleNamespace(id=55, external_1c_id="product-55")]),
        address_repository=FakeAddressRepository(),
        pickup_point_repository=FakePickupPointRepository(),
        delivery_time_slot_repository=SimpleNamespace(
            get_by_id=AsyncMock(return_value=SimpleNamespace(label="10:00–12:00")),
        ),
        order_payload_builder=OneCOrderPayloadBuilder(),
        integration_log_repository=integration_log_repository,
        one_c_integration_service=one_c_service,
        order_cache_service=OrderCacheService(),
        profile_cache_service=profile_cache_service,
    )
    return SimpleNamespace(
        response=response,
        order=order,
        redis_service=redis_service,
        integration_log_repository=integration_log_repository,
        one_c_service=one_c_service,
        profile_cache_service=profile_cache_service,
        commiter=commiter,
    )


async def get_order_print(
    *, orders=None, order_id: int = 101, role=UserRole.ADMIN, repository=None, time_slot=None, address=None,
    user=None, items=None,
):
    repository = repository or FakeOrderRepository(orders or [build_order(order_id=order_id, order_number="ORD-000101")])
    return await AdminOrderPrintService().get_print_data(
        session=None,
        user=user or build_user(role=role),
        order_id=order_id,
        permission_service=PermissionService(),
        order_repository=repository,
        order_item_repository=FakeOrderItemRepository(items or [build_order_item()]),
        address_repository=FakeAddressRepository(address),
        pickup_point_repository=FakePickupPointRepository(),
        delivery_time_slot_repository=SimpleNamespace(get_by_id=AsyncMock(return_value=time_slot)),
    )


@pytest.mark.asyncio
async def test_admin_get_orders_success() -> None:
    response = await get_orders(
        orders=[
            build_order(order_id=1, order_number="ORD-000001"),
            build_order(order_id=2, order_number="ORD-000002"),
        ],
    )

    assert response.total == 2
    assert [item.order_number for item in response.items] == ["ORD-000002", "ORD-000001"]
    assert response.page == 1
    assert response.limit == 50


@pytest.mark.asyncio
async def test_admin_get_orders_filters_by_status() -> None:
    response = await get_orders(
        orders=[
            build_order(order_id=1, order_number="ORD-000001", status="new"),
            build_order(order_id=2, order_number="ORD-000002", status="cancelled"),
        ],
        query=AdminOrderListQueryParams(status="cancelled"),
    )

    assert response.total == 1
    assert response.items[0].status == "cancelled"


@pytest.mark.asyncio
async def test_admin_get_orders_filters_by_payment_status() -> None:
    response = await get_orders(
        orders=[
            build_order(order_id=1, order_number="ORD-000001", payment_status="paid"),
            build_order(order_id=2, order_number="ORD-000002", payment_status="unpaid"),
        ],
        query=AdminOrderListQueryParams(payment_status="paid"),
    )

    assert response.total == 1
    assert response.items[0].payment_status == "paid"


@pytest.mark.asyncio
async def test_admin_get_orders_searches_by_q() -> None:
    response = await get_orders(
        orders=[
            build_order(order_id=1, order_number="ORD-000001", customer_name="Иван Иванов"),
            build_order(order_id=2, order_number="ORD-000002", customer_name="Петр Петров"),
        ],
        query=AdminOrderListQueryParams(q="петр"),
    )

    assert response.total == 1
    assert response.items[0].customer_name == "Петр Петров"


@pytest.mark.asyncio
async def test_admin_get_orders_filters_by_sync_status() -> None:
    response = await get_orders(
        orders=[
            build_order(order_id=1, order_number="ORD-000001", sync_status="pending"),
            build_order(order_id=2, order_number="ORD-000002", sync_status="synced"),
        ],
        query=AdminOrderListQueryParams(sync_status="synced"),
    )

    assert response.total == 1
    assert response.items[0].sync_status == "synced"


@pytest.mark.asyncio
async def test_admin_get_orders_pagination() -> None:
    response = await get_orders(
        orders=[
            build_order(order_id=1, order_number="ORD-000001"),
            build_order(order_id=2, order_number="ORD-000002"),
            build_order(order_id=3, order_number="ORD-000003"),
        ],
        query=AdminOrderListQueryParams(page=2, limit=2),
    )

    assert response.total == 3
    assert response.pages == 2
    assert [item.order_number for item in response.items] == ["ORD-000001"]


@pytest.mark.asyncio
async def test_admin_get_orders_no_permission_error() -> None:
    with pytest.raises(AdminAuthAccessDeniedError):
        await get_orders(
            orders=[build_order(order_id=1, order_number="ORD-000001")],
            role=UserRole.PICKER,
        )


@pytest.mark.asyncio
async def test_admin_get_orders_returns_cached_response() -> None:
    redis_service = FakeRedisService()
    cached_response = AdminOrderListResponse.build(
        items=[build_item(build_order(order_id=1, order_number="ORD-CACHED"))],
        total=1,
        page=1,
        limit=50,
    )
    await OrderCacheService().set_admin_list(
        redis_service=redis_service,
        query_hash="cached",
        response=cached_response,
        ttl_seconds=60,
    )
    repository = FakeOrderRepository([build_order(order_id=2, order_number="ORD-DB")])

    from source.utils.query_hash import build_query_hash

    query = AdminOrderListQueryParams()
    redis_service.values[f"admin:orders:list:{build_query_hash(query.model_dump())}"] = cached_response.model_dump_json()

    response = await get_orders(query=query, redis_service=redis_service, repository=repository)

    assert response.items[0].order_number == "ORD-CACHED"
    assert repository.list_calls == 0
    assert repository.count_calls == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("refund_status,reserved,expected", [
    (None, "0", "375"),
    ("partial_refunded", "124.56", "250.44"),
    ("partial_refunded", "375", "0"),
    ("pending", "10", "0"),
    ("refunded", "375", "0"),
])
async def test_admin_order_refund_balance(refund_status, reserved, expected):
    payment = build_payment()
    payment.refund_status = refund_status
    detail = await get_order_detail(payment=payment, reserved=Decimal(reserved))
    assert detail.payment.refundable_amount == Decimal(expected)
    assert [row.amount for row in detail.payment.refunds] == ([Decimal(reserved)] if refund_status else [])


@pytest.mark.asyncio
@pytest.mark.parametrize("status,provider_id", [("pending", "pay_1"), ("paid", "robokassa-1"), ("paid", None)])
async def test_unavailable_refunds_show_zero_balance(status, provider_id):
    payment = build_payment()
    payment.status = status
    payment.provider_payment_id = provider_id
    detail = await get_order_detail(payment=payment)
    assert detail.payment.refundable_amount == 0


@pytest.mark.asyncio
async def test_missing_order_email_uses_verified_owner_without_caching_profile():
    redis = FakeRedisService()
    order = build_order(order_id=101, order_number="ORD-000101", customer_email=None)
    owner = SimpleNamespace(is_active=True, is_deleted=False, phone=order.customer_phone,
                            email="profile@example.com", is_email_verified=True)
    session = AsyncMock()
    session.get.return_value = owner
    detail = await get_order_detail(session=session, orders=[order], redis_service=redis)
    assert detail.customer.email == owner.email
    assert order.customer_email is None
    assert session.get.await_args.args[1] == order.user_id
    owner.is_email_verified = False
    cached = await get_order_detail(session=session, repository=FakeOrderRepository([]), redis_service=redis)
    assert cached.customer.email is None
    owner.is_email_verified = True
    owner.is_deleted = True
    cached = await get_order_detail(session=session, repository=FakeOrderRepository([]), redis_service=redis)
    assert cached.customer.email is None


@pytest.mark.asyncio
async def test_admin_get_order_detail_success() -> None:
    response = await get_order_detail()

    assert response.id == 101
    assert response.order_number == "ORD-000101"
    assert response.customer.name == "Иван Иванов"
    assert response.address.city == "Москва"
    assert response.items[0].product_name == "Яблоки красные"
    assert response.payment.status == "paid"


@pytest.mark.asyncio
@pytest.mark.parametrize("legacy_cache", [False, True])
async def test_admin_order_detail_preserves_internal_comment(legacy_cache) -> None:
    order = build_order(order_id=101, order_number="ORD-000101")
    order.internal_comment = "Служебная информация"
    redis_service = FakeRedisService()
    if legacy_cache:
        cached_response = await get_order_detail(orders=[order])
        redis_service.values["admin:orders:detail:101"] = cached_response.model_dump_json(exclude={"internal_comment"})

    response = await get_order_detail(orders=[order], redis_service=redis_service)

    assert response.internal_comment == order.internal_comment
    assert "internal_comment" in response.model_fields_set


@pytest.mark.asyncio
@pytest.mark.parametrize("actor", ["admin", "customer"])
@pytest.mark.parametrize("legacy_cache", [False, True])
async def test_admin_detail_explains_cancellation_without_exposing_actor_id(actor, legacy_cache) -> None:
    order = build_order(order_id=101, order_number="ORD-000101", status="cancelled")
    order.cancelled_at = datetime(2026, 5, 17, 10, 15)
    order.cancelled_by = actor
    order.cancelled_by_user_id = 137
    order.cancel_reason = "Не получилось забрать"
    redis = FakeRedisService()
    if legacy_cache:
        old = await get_order_detail(orders=[order])
        redis.values["admin:orders:detail:101"] = old.model_dump_json(exclude={"cancelled_by", "cancelled_at"})

    response = await get_order_detail(orders=[order], redis_service=redis)

    assert response.cancelled_by == actor
    assert response.cancelled_at == order.cancelled_at
    assert response.cancel_reason == order.cancel_reason
    assert "cancelled_by_user_id" not in response.model_dump()


@pytest.mark.asyncio
async def test_admin_get_order_detail_not_found_error() -> None:
    with pytest.raises(OrderNotFoundError):
        await get_order_detail(orders=[], repository=FakeOrderRepository([]))


@pytest.mark.asyncio
async def test_admin_get_order_detail_no_permission_error() -> None:
    with pytest.raises(AdminAuthAccessDeniedError):
        await get_order_detail(role=UserRole.PICKER)


@pytest.mark.asyncio
async def test_admin_get_order_detail_returns_cached_response() -> None:
    redis_service = FakeRedisService()
    cached_response = await get_order_detail()
    await OrderCacheService().set_admin_detail(
        redis_service=redis_service,
        order_id=101,
        response=cached_response,
        ttl_seconds=60,
    )
    repository = FakeOrderRepository([build_order(order_id=102, order_number="ORD-DB")])

    response = await get_order_detail(redis_service=redis_service, repository=repository)

    assert response.order_number == "ORD-000101"
    assert repository.list_calls == 0


@pytest.mark.asyncio
async def test_admin_get_order_detail_returns_sync_fields() -> None:
    order = build_order(order_id=101, order_number="ORD-000101", sync_status="pending")
    order.external_1c_id = "1c-101"

    response = await get_order_detail(orders=[order])

    assert response.sync_status == "pending"
    assert response.external_1c_id == "1c-101"


@pytest.mark.asyncio
async def test_admin_update_order_status_success() -> None:
    order = build_order(order_id=101, order_number="ORD-000101", status="new")
    result = await update_order_status(order=order)

    assert result.response.id == 101
    assert result.response.order_number == "ORD-000101"
    assert result.response.status == "assembling"
    assert order.status == "assembling"
    assert order.sync_status == "pending_status_update"
    assert result.commiter.committed is True


@pytest.mark.asyncio
async def test_admin_update_order_status_invalid_transition() -> None:
    order = build_order(order_id=101, order_number="ORD-000101", status="completed")

    with pytest.raises(OrderStatusTransitionError):
        await update_order_status(order=order, status="assembling")


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["pending_payment", "new", "confirmed", "awaiting_confirmation"])
async def test_admin_cannot_bypass_cancellation_side_effects_by_changing_status(status) -> None:
    order = build_order(order_id=101, order_number="ORD-000101", status=status)
    with pytest.raises(OrderStatusTransitionError):
        await update_order_status(order=order, status="cancelled")
    assert order.status == status


@pytest.mark.asyncio
async def test_pickup_confirms_reserved_coupon_only_when_handed_over():
    order = build_order(order_id=101, order_number="ORD-000101", status="assembled", payment_status="paid")
    order.delivery_type = "pickup"
    order.address_id = None
    ready = await update_order_status(order=order, status="ready_for_pickup")
    assert ready.usages.confirmed_order_ids == []
    done = await update_order_status(order=order, status="completed")
    assert done.usages.confirmed_order_ids == [101]
    repeated = await update_order_status(order=order, status="completed")
    assert repeated.usages.confirmed_order_ids == []


@pytest.mark.asyncio
async def test_admin_update_order_status_not_found() -> None:
    with pytest.raises(OrderNotFoundError):
        await update_order_status(order=None)


@pytest.mark.asyncio
async def test_admin_update_order_status_creates_history() -> None:
    order = build_order(order_id=101, order_number="ORD-000101", status="new")
    result = await update_order_status(order=order)

    assert len(result.history_repository.items) == 1
    history = result.history_repository.items[0]
    assert history.order_id == 101
    assert history.old_status == "new"
    assert history.status == "assembling"
    assert history.comment == "Заказ передан в сборку"
    assert history.changed_by == 1


@pytest.mark.asyncio
async def test_admin_update_order_status_creates_notification() -> None:
    order = build_order(order_id=101, order_number="ORD-000101", status="new")
    result = await update_order_status(order=order, notify_customer=True)

    assert result.notification_service.notified is True
    assert len(result.notification_repository.notifications) == 1
    assert result.notification_repository.notifications[0].type == "order_status"


@pytest.mark.asyncio
async def test_admin_update_order_status_invalidates_cache() -> None:
    order = build_order(order_id=101, order_number="ORD-000101", status="new")
    result = await update_order_status(order=order)

    assert "admin:orders:*" in result.redis_service.deleted_patterns
    assert "orders:my:1:*" in result.redis_service.deleted_patterns
    assert "orders:detail:1:101" in result.redis_service.deleted
    assert "orders:status:1:101" in result.redis_service.deleted
    assert "profile:summary:1" in result.redis_service.deleted
    assert "profile:orders:1:*" in result.redis_service.deleted_patterns
    assert "admin:users:1:orders:*" in result.redis_service.deleted_patterns
    assert result.profile_cache_service.orders_invalidated is True
    assert result.profile_cache_service.summary_deleted is True


@pytest.mark.asyncio
async def test_admin_update_order_comment_success() -> None:
    order = build_order(order_id=101, order_number="ORD-000101", status="new")
    result = await update_order(order=order, data=AdminOrderUpdateRequest(comment="Новый комментарий"))

    assert result.response.id == 101
    assert result.response.comment == "Новый комментарий"
    assert order.comment == "Новый комментарий"
    assert order.sync_status == "pending_update"
    assert result.commiter.committed is True


def test_admin_update_order_forbids_final_price() -> None:
    with pytest.raises(OrderFieldNotEditableError):
        AdminOrderService().validate_update_payload_fields(payload={"final_price": "100.00"})


@pytest.mark.asyncio
async def test_admin_update_order_not_found() -> None:
    with pytest.raises(OrderNotFoundError):
        await update_order(order=None, data=AdminOrderUpdateRequest(comment="Новый комментарий"))


@pytest.mark.asyncio
async def test_admin_update_order_invalid_status() -> None:
    order = build_order(order_id=101, order_number="ORD-000101", status="completed")

    with pytest.raises(OrderUpdateNotAllowedError):
        await update_order(order=order, data=AdminOrderUpdateRequest(comment="Новый комментарий"))


@pytest.mark.asyncio
async def test_admin_update_order_creates_audit_log() -> None:
    order = build_order(order_id=101, order_number="ORD-000101", status="new")
    result = await update_order(
        order=order,
        data=AdminOrderUpdateRequest(
            customer_name="Иван Петров",
            internal_comment="Позвонить перед сборкой",
        ),
    )

    assert len(result.audit_repository.logs) == 1
    log = result.audit_repository.logs[0]
    assert log["event"] == "admin_order_update"
    assert log["details"]["order_id"] == 101
    assert log["details"]["diff"]["customer_name"] == {
        "old": "Иван Иванов",
        "new": "Иван Петров",
    }
    assert log["details"]["diff"]["internal_comment"] == {
        "old": None,
        "new": "Позвонить перед сборкой",
    }


@pytest.mark.asyncio
async def test_admin_update_order_invalidates_cache() -> None:
    order = build_order(order_id=101, order_number="ORD-000101", status="new")
    result = await update_order(order=order, data=AdminOrderUpdateRequest(comment="Новый комментарий"))

    assert "admin:orders:*" in result.redis_service.deleted_patterns
    assert "orders:my:1:*" in result.redis_service.deleted_patterns
    assert "profile:orders:1:*" in result.redis_service.deleted_patterns
    assert "orders:detail:1:101" in result.redis_service.deleted
    assert "orders:status:1:101" in result.redis_service.deleted
    assert "profile:summary:1" in result.redis_service.deleted
    assert result.profile_cache_service.orders_invalidated is True
    assert result.profile_cache_service.summary_deleted is True


@pytest.mark.asyncio
async def test_admin_confirm_order_success() -> None:
    order = build_order(order_id=101, order_number="ORD-000101", status="new")
    result = await confirm_order(order=order)

    assert result.response.message == "Заказ подтверждён"
    assert result.response.order.id == 101
    assert result.response.order.order_number == "ORD-000101"
    assert result.response.order.status == "confirmed"
    assert order.status == "confirmed"
    assert result.commiter.committed is True


@pytest.mark.asyncio
async def test_admin_confirm_order_invalid_status() -> None:
    order = build_order(order_id=101, order_number="ORD-000101", status="assembling")

    with pytest.raises(OrderConfirmNotAllowedError):
        await confirm_order(order=order)


@pytest.mark.asyncio
async def test_admin_confirm_order_not_found() -> None:
    with pytest.raises(OrderNotFoundError):
        await confirm_order(order=None)


@pytest.mark.asyncio
async def test_admin_confirm_order_no_permission() -> None:
    order = build_order(order_id=101, order_number="ORD-000101", status="new")

    with pytest.raises(AdminAuthAccessDeniedError):
        await confirm_order(order=order, role=UserRole.PICKER)


@pytest.mark.asyncio
async def test_admin_confirm_order_creates_status_history() -> None:
    order = build_order(order_id=101, order_number="ORD-000101", status="awaiting_confirmation")
    result = await confirm_order(order=order)

    assert len(result.history_repository.items) == 1
    history = result.history_repository.items[0]
    assert history.order_id == 101
    assert history.old_status == "awaiting_confirmation"
    assert history.status == "confirmed"
    assert history.comment == "Заказ подтверждён"
    assert history.changed_by == 1


@pytest.mark.asyncio
async def test_admin_confirm_order_sets_sync_status_pending() -> None:
    order = build_order(order_id=101, order_number="ORD-000101", status="new", sync_status="synced")
    await confirm_order(order=order)

    assert order.sync_status == "pending"


@pytest.mark.asyncio
async def test_admin_cancel_order_success() -> None:
    order = build_order(order_id=101, order_number="ORD-000101", status="confirmed")
    result = await cancel_order(order=order)

    assert result.response.message == "Заказ отменён"
    assert result.response.order.id == 101
    assert result.response.order.status == "cancelled"
    assert result.response.order.cancel_reason == "Нет товара на складе"
    assert order.cancelled_by == "admin"
    assert order.cancelled_by_user_id == 1
    assert result.audit_repository.logs[0]["event"] == "admin_order_cancel"
    assert result.commiter.committed is True


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["delivered", "completed"])
async def test_admin_cancel_order_completed_not_allowed(status) -> None:
    order = build_order(order_id=101, order_number="ORD-000101", status=status)

    with pytest.raises(OrderCompletedCancellationError):
        await cancel_order(order=order)
    assert order.status == status


@pytest.mark.asyncio
@pytest.mark.parametrize("payment_status", ["paid", "partial_refunded"])
async def test_admin_cancel_paid_order_creates_refund_request(monkeypatch, payment_status) -> None:
    monkeypatch.setattr("source.services.admin_order.settings.payments.auto_refund_enabled", True)
    order = build_order(order_id=101, order_number="ORD-000101", status="confirmed", payment_status=payment_status)
    payment = SimpleNamespace(id=1, refund_status=None)
    result = await cancel_order(order=order, payment=payment)

    assert result.payment_service.refund_requested is True


@pytest.mark.asyncio
@pytest.mark.parametrize("payment_status,refund_status", [("paid", None), ("partial_refunded", "partial_refunded")])
async def test_admin_cancel_captured_order_marks_remaining_manual_refund(monkeypatch, payment_status, refund_status):
    monkeypatch.setattr("source.services.admin_order.settings.payments.auto_refund_enabled", False)
    order = build_order(order_id=101, order_number="ORD-000101", status="confirmed", payment_status=payment_status)
    payment = SimpleNamespace(id=1, refund_status=refund_status)
    result = await cancel_order(order=order, payment=payment)
    assert result.order.status == "cancelled"
    assert result.payment.refund_status == "pending"
    assert result.payment_service.refund_requested is False


@pytest.mark.asyncio
async def test_admin_cancel_order_releases_stock() -> None:
    order = build_order(order_id=101, order_number="ORD-000101", status="confirmed")
    product = SimpleNamespace(
        id=55,
        slug="apples",
        name="Яблоки красные",
        is_active=True,
        is_deleted=False,
        is_available=True,
        stock_quantity=Decimal("10.0"),
    )
    result = await cancel_order(order=order, product=product)

    assert result.product.stock_quantity == Decimal("11.5")
    assert result.promo_code_usage_repository.cancelled_order_id == 101


@pytest.mark.asyncio
async def test_admin_cancel_order_sets_sync_status_pending_cancel() -> None:
    order = build_order(order_id=101, order_number="ORD-000101", status="confirmed", sync_status="synced")
    await cancel_order(order=order)

    assert order.sync_status == "pending_cancel"


@pytest.mark.asyncio
async def test_admin_order_cancellation_is_final_if_notification_delivery_fails(monkeypatch) -> None:
    dispatch = AsyncMock(side_effect=TimeoutError("push unavailable"))
    monkeypatch.setattr(FakeNotificationService, "notify_order_cancelled", dispatch)
    order = build_order(order_id=101, order_number="ORD-000101", status="confirmed")
    result = await cancel_order(order=order)

    dispatch.assert_awaited_once()
    assert result.response.order.status == "cancelled"
    assert result.commiter.committed and not result.commiter.rolled_back
    assert "admin:orders:*" in result.redis_service.deleted_patterns
    assert "orders:detail:1:101" in result.redis_service.deleted
    assert "profile:orders:1:*" in result.redis_service.deleted_patterns


@pytest.mark.asyncio
async def test_admin_cancel_order_invalidates_cache() -> None:
    order = build_order(order_id=101, order_number="ORD-000101", status="confirmed")
    result = await cancel_order(order=order)

    assert "admin:orders:*" in result.redis_service.deleted_patterns
    assert "orders:my:1:*" in result.redis_service.deleted_patterns
    assert "profile:orders:1:*" in result.redis_service.deleted_patterns
    assert "orders:detail:1:101" in result.redis_service.deleted
    assert "orders:status:1:101" in result.redis_service.deleted
    assert "profile:summary:1" in result.redis_service.deleted


@pytest.mark.asyncio
async def test_admin_sync_order_1c_success(monkeypatch) -> None:
    monkeypatch.setattr("source.services.admin_order.settings.one_c.sync_enabled", True)
    order = build_order(order_id=101, order_number="ORD-000101", status="confirmed", sync_status="pending")
    result = await sync_order_1c(order=order)

    assert result.response.order_id == 101
    assert result.response.order_number == "ORD-000101"
    assert result.response.sync_status == "synced"
    assert result.response.external_1c_id == "1c-doc-123"
    assert order.sync_status == "synced"
    assert order.sync_error is None
    assert order.last_sync_at is not None
    assert result.one_c_service.payloads[0]["order_number"] == "ORD-000101"
    assert "api_token" not in result.integration_log_repository.logs[0]["request_payload"]


@pytest.mark.asyncio
async def test_manual_sync_sends_the_bridge_contract_with_fulfillment_warehouse(monkeypatch) -> None:
    monkeypatch.setattr(settings.one_c, "sync_enabled", True)
    order = build_order(order_id=101, order_number="ORD-000101", status="confirmed")
    order.fulfilling_store_id = 7
    order.delivery_time_slot_id = 4
    result = await sync_order_1c(order=order)
    payload = OneCOrderPayloadResponse.model_validate(result.one_c_service.payloads[0])
    assert (payload.id, payload.sync_status) == (101, "pending")
    assert payload.delivery.warehouse_external_1c_id == "warehouse-7"
    assert payload.delivery.address == "Москва, Тверская 10, кв. 15"
    assert payload.delivery.time_slot == "10:00–12:00"
    assert payload.items[0].product_external_1c_id == "product-55"
    assert payload.items[0].quantity == Decimal("1.5")
    assert payload.totals.final_price == order.final_price


@pytest.mark.asyncio
@pytest.mark.parametrize("reply", [
    {"external_1c_id": "doc", "status": "cancelled"},
    {"external_1c_id": "doc", "status": "error"},
    {"external_1c_id": "   "},
    {"external_1c_id": "x" * 101},
    {"status": "reserved"},
    {"external_1c_id": "doc", "success": False},
])
async def test_manual_sync_rejects_unconfirmed_reservation(monkeypatch, reply) -> None:
    monkeypatch.setattr(settings.one_c, "sync_enabled", True)
    order = build_order(order_id=101, order_number="ORD-000101", status="confirmed")
    order.external_1c_id = "previous"
    with pytest.raises(OneCSyncError):
        await sync_order_1c(order=order, one_c_service=FakeOneCIntegrationService(response=reply))
    assert order.sync_status == "error"
    assert order.external_1c_id == "previous"


@pytest.mark.asyncio
async def test_admin_sync_order_1c_disabled(monkeypatch) -> None:
    monkeypatch.setattr("source.services.admin_order.settings.one_c.sync_enabled", False)
    order = build_order(order_id=101, order_number="ORD-000101", status="confirmed", sync_status="pending")

    with pytest.raises(OneCIntegrationDisabledError):
        await sync_order_1c(order=order)


@pytest.mark.asyncio
async def test_admin_sync_order_1c_already_synced_without_force(monkeypatch) -> None:
    monkeypatch.setattr("source.services.admin_order.settings.one_c.sync_enabled", True)
    order = build_order(order_id=101, order_number="ORD-000101", status="confirmed", sync_status="synced")

    with pytest.raises(OrderAlreadySyncedError):
        await sync_order_1c(order=order)


@pytest.mark.asyncio
async def test_admin_sync_order_1c_force_repeats_sync(monkeypatch) -> None:
    monkeypatch.setattr("source.services.admin_order.settings.one_c.sync_enabled", True)
    order = build_order(order_id=101, order_number="ORD-000101", status="confirmed", sync_status="synced")
    one_c_service = FakeOneCIntegrationService(response={"external_1c_id": "1c-doc-forced"})

    result = await sync_order_1c(order=order, force=True, one_c_service=one_c_service)

    assert result.response.external_1c_id == "1c-doc-forced"
    assert len(one_c_service.payloads) == 1


@pytest.mark.asyncio
async def test_admin_sync_order_1c_error_is_saved(monkeypatch) -> None:
    monkeypatch.setattr("source.services.admin_order.settings.one_c.sync_enabled", True)
    order = build_order(order_id=101, order_number="ORD-000101", status="confirmed", sync_status="pending")
    one_c_service = FakeOneCIntegrationService(error=OneCSyncError("1C unavailable"))

    with pytest.raises(OneCSyncError):
        await sync_order_1c(order=order, one_c_service=one_c_service)

    assert order.sync_status == "error"
    assert order.sync_error == "1C unavailable"
    assert order.last_sync_at is not None


@pytest.mark.asyncio
async def test_admin_sync_order_1c_creates_integration_log(monkeypatch) -> None:
    monkeypatch.setattr("source.services.admin_order.settings.one_c.sync_enabled", True)
    order = build_order(order_id=101, order_number="ORD-000101", status="confirmed", sync_status="pending")
    result = await sync_order_1c(order=order)

    assert len(result.integration_log_repository.logs) == 1
    log = result.integration_log_repository.logs[0]
    assert log["system"] == "1c"
    assert log["entity_type"] == "order"
    assert log["entity_id"] == 101
    assert log["action"] == "sync_order"
    assert log["status"] == "success"


@pytest.mark.asyncio
async def test_admin_order_print_json_success() -> None:
    response = await get_order_print()

    assert response.order_number == "ORD-000101"
    assert response.customer_name == "Иван Иванов"
    assert response.delivery_type == "delivery"
    assert response.address == "Москва, Тверская, 10, кв. 15"
    assert response.items[0].name == "Яблоки красные"
    assert response.items[0].quantity == Decimal("1.5")
    assert response.items[0].unit == "kg"
    assert response.comment == "Позвонить заранее"
    assert response.final_price == Decimal("3250.00")


@pytest.mark.asyncio
async def test_admin_print_picking_revision_tracks_worker_order_and_items() -> None:
    item = build_order_item()
    initial = (await get_order_print(items=[item])).picking_revision
    assert initial and initial == (await get_order_print()).picking_revision
    user = build_user()
    user.id += 1
    assert initial != (await get_order_print(user=user)).picking_revision
    assert initial != (await get_order_print(order_id=102)).picking_revision
    item.quantity += Decimal("0.5")
    assert initial != (await get_order_print(items=[item])).picking_revision
    other = build_order_item()
    other.id += 1
    assert initial != (await get_order_print(items=[other])).picking_revision
    assert (await get_order_print(items=[other, item])).picking_revision != (
        await get_order_print(items=[item, other])
    ).picking_revision


@pytest.mark.asyncio
async def test_admin_order_print_html_success() -> None:
    response = await get_order_print()
    html = AdminOrderPrintService().render_html(data=response)

    assert "<!doctype html>" in html
    assert "html{color-scheme:light;background:#fff;}" in html
    assert html.count("<main>") == html.count("</main>") == 1
    assert html.index("<main>") < html.index("<h1>") < html.index("<table>") < html.index("</main>")
    assert "ORD-000101" in html
    assert "Яблоки красные" in html
    assert "Позвонить заранее" in html


@pytest.mark.asyncio
async def test_order_print_omits_empty_item_comments_but_preserves_real_escaped_comments() -> None:
    response = await get_order_print()
    service = AdminOrderPrintService()
    assert "<th>Комментарий</th>" not in service.render_html(data=response)
    response.items[0].article = "A<3&1"
    response.items[0].comment = '<script>alert("item")</script>'
    html = service.render_html(data=response)
    assert "Арт. A&lt;3&amp;1" in html
    assert "<th>Комментарий</th>" in html
    assert "&lt;script&gt;alert(&quot;item&quot;)&lt;/script&gt;" in html
    assert "<script>" not in html


@pytest.mark.asyncio
async def test_admin_order_print_not_found() -> None:
    with pytest.raises(OrderNotFoundError):
        await get_order_print(orders=[], repository=FakeOrderRepository([]))


@pytest.mark.asyncio
async def test_admin_order_print_no_permission() -> None:
    with pytest.raises(AdminAuthAccessDeniedError):
        await get_order_print(role=UserRole.CUSTOMER)


def test_admin_order_print_invalid_format() -> None:
    with pytest.raises(OrderPrintFormatError):
        AdminOrderPrintService().validate_format(format="pdf")


@pytest.mark.asyncio
@pytest.mark.parametrize("label,expected", [("Утренний интервал", "Утренний интервал"), (None, "10:00–12:00")])
async def test_admin_order_detail_preserves_selected_delivery_date_and_interval(label, expected) -> None:
    from datetime import date, time

    order = build_order(order_id=101, order_number="ORD-000101")
    order.delivery_date = date(2026, 5, 12)
    order.delivery_time_slot_id = 22
    slot = SimpleNamespace(id=22, label=label, start_time=time(10), end_time=time(12))

    response = await get_order_detail(orders=[order], time_slot=slot)

    assert response.delivery_date == order.delivery_date
    assert response.delivery_time_slot_id == 22
    assert response.delivery_time_slot_label == expected


@pytest.mark.asyncio
async def test_order_print_contains_receiving_date_and_escapes_interval_label() -> None:
    from datetime import date, time

    order = build_order(order_id=101, order_number="ORD-000101")
    order.delivery_date = date(2026, 5, 12)
    order.delivery_time_slot_id = 22
    slot = SimpleNamespace(id=22, label='<script>alert("slot")</script>', start_time=time(10), end_time=time(12))

    response = await get_order_print(orders=[order], time_slot=slot)
    html = AdminOrderPrintService().render_html(data=response)

    assert response.delivery_date == order.delivery_date
    assert response.delivery_time_slot_id == 22
    assert response.delivery_time_slot_label == slot.label
    assert "Дата получения: 12.05.2026" in html
    assert "Время получения: &lt;script&gt;" in html
    assert "<script>" not in html


@pytest.mark.asyncio
@pytest.mark.parametrize("quantity,expected", [("1.500", "1,5"), ("1000.000", "1000"), ("0.125", "0,125")])
async def test_order_print_formats_quantity_without_decimal_padding_or_scientific_notation(quantity, expected) -> None:
    response = await get_order_print()
    response.items[0].quantity = Decimal(quantity)

    html = AdminOrderPrintService().render_html(data=response)

    assert f"<td>{expected}</td>" in html


@pytest.mark.asyncio
async def test_order_print_uses_moscow_time_localized_receiving_method_and_ruble_amount() -> None:
    from datetime import UTC

    response = await get_order_print()
    response.created_at = datetime(2026, 5, 12, 10, 5, tzinfo=UTC)
    response.delivery_type = "pickup"
    response.final_price = Decimal("1234.50")

    html = AdminOrderPrintService().render_html(data=response)

    assert "Дата оформления (МСК): 12.05.2026 13:05" in html
    assert "Получение: Самовывоз" in html
    assert "Итого: 1 234,50 ₽" in html
    assert 'name="viewport"' in html
    assert "overflow-wrap:anywhere" in html


@pytest.mark.asyncio
@pytest.mark.parametrize("legacy_cache", [False, True])
async def test_admin_order_detail_keeps_complete_address_and_refreshes_legacy_cache(legacy_cache):
    address = SimpleNamespace(city="Москва", street="Тверская", house="10", apartment="15",
                              latitude=55.76, longitude=37.6, building="Б", entrance="3", floor="4",
                              intercom="99", comment="Зелёная дверь")
    redis = FakeRedisService()
    if legacy_cache:
        cached = await get_order_detail(address=address)
        redis.values["admin:orders:detail:101"] = cached.model_dump_json(exclude={"address": {"building", "entrance", "floor", "intercom", "comment"}})
    response = await get_order_detail(address=address, redis_service=redis)
    assert response.address.model_dump() == vars(address)


@pytest.mark.asyncio
async def test_order_print_preserves_complete_delivery_instructions_and_escapes_html():
    address = SimpleNamespace(city="Москва", street="Тверская", house="10", apartment="15",
                              building="Б", entrance="3", floor="4", intercom="99", comment="Зелёная дверь <&>")
    response = await get_order_print(address=address)
    for value in ["корп. Б", "подъезд 3", "этаж 4", "домофон 99", address.comment]:
        assert value in response.address
    html = AdminOrderPrintService().render_html(data=response)
    assert "Зелёная дверь &lt;&amp;&gt;" in html
    assert address.comment not in html


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["confirm", "status", "cancel"])
async def test_admin_action_does_not_dispatch_customer_notifications_without_consent(operation):
    order = build_order(order_id=101, order_number="NOTICE-CHOICE", status="new")
    execute = {"confirm": confirm_order, "status": update_order_status, "cancel": cancel_order}[operation]
    result = await execute(order=order, notify_customer=False)
    assert result.notification_service.notified is False
