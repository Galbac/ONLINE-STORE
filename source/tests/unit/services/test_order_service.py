from datetime import date, datetime, time, timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException
from pydantic import ValidationError

from source.api.dependencies import resolve_access_token
from source.db.models.choises.enum import UserRole
from source.errors.auth import (
    CartEmptyError,
    OrderAccessDeniedError,
    OrderAddressAccessDeniedError,
    OrderNotFoundError,
    OrderAlreadyCancelledError,
    OrderCancellationNotAllowedError,
    OrderItemsNotFoundError,
    OrderPickupPointInactiveError,
    OrderPromoCodeInvalidError,
    OrderUnavailableItemsError,
    PhoneVerificationRequiredError,
    OrderMaintenanceError,
    OrderPaymentMethodUnavailableError,
    OrderDeliveryPriceChangedError,
    RepeatOrderUnavailableError,
)
from source.repositories.order import ACTIVE_ORDER_STATUSES
from source.schemas.pydantic.order import OrderCancelRequest, OrderCreateRequest, RepeatOrderRequest
from source.schemas.pydantic.order import OrderDetailResponse, OrderMyListQueryParams, OrderMyListResponse, OrderShortResponse, OrderStatusResponse
from source.services.cart import CartCalculatorService, CartService
from source.services.delivery import DeliveryService, DeliveryTimeSlotService, DeliveryZoneService
from source.errors.delivery import DeliveryTimeSlotUnavailableError, StoreHoursChangedError
from source.services.delivery_cache import DeliveryCacheService
from source.services.one_c import OneCIntegrationService
from source.services.order import OrderService
from source.services.order_cache import OrderCacheService
from source.services.order_status import ORDER_STATUSES
from source.utils.query_hash import build_query_hash
from source.services.payment import PaymentService
from source.services.promo_code import PromoCodeService
from source.services.stock import StockService
from source.db.models.product import Product
from source.tests.fixtures.product_session import product_session

from source.tests.unit.services.test_delivery_service import FakeDeliverySettingsRepository, FakeDeliveryZoneRepository


class FakeCommiter:
    def __init__(self) -> None:
        self.committed = False
        self.rolled_back = False

    async def commit(self) -> None:
        self.committed = True

    async def rollback(self) -> None:
        self.rolled_back = True


class FakeSettingsRepository:
    def __init__(self, store_settings=None):
        self.settings = store_settings or SimpleNamespace(
            maintenance_mode=False, online_payment_enabled=True, pay_on_delivery_enabled=True,
        )

    async def get_or_create_default(self, *, session):
        return self.settings, False


class FakeCartRepository:
    def __init__(self, cart) -> None:
        self.cart = cart
        if cart is not None and not hasattr(cart, "store_id"):
            cart.store_id = None

    async def get_by_user_id(self, *, session, user_id: int, for_update: bool = False):
        return self.cart if self.cart and self.cart.user_id == user_id else None

    async def get_or_create_by_user_id(self, *, session, user_id: int):
        if self.cart is None:
            self.cart = SimpleNamespace(id=10, user_id=user_id, promo_code_id=None, store_id=None)
        return self.cart

    async def clear_promo_code(self, *, session, cart):
        cart.promo_code_id = None
        return cart


class FakeCartItemRepository:
    def __init__(self, items) -> None:
        self.items = items
        self.cleared = False

    async def get_by_cart_id(self, *, session, cart_id: int):
        return self.items

    async def delete(self, *, session, cart_item) -> None:
        self.items.remove(cart_item)
        self.cleared = not self.items

    async def delete_by_cart_id(self, *, session, cart_id: int) -> None:
        self.items = []
        self.cleared = True

    async def add_many(self, *, session, cart_id, current_items, additions):
        for product, quantity in additions:
            await self.create_or_update(session=session, cart_id=cart_id, product=product, quantity=quantity)

    async def create_or_update(self, *, session, cart_id: int, product, quantity: Decimal):
        item = next((item for item in self.items if item.product_id == product.id), None)
        if item is None:
            item = SimpleNamespace(
                id=len(self.items) + 1,
                cart_id=cart_id,
                product_id=product.id,
                name=product.name,
                quantity=quantity,
                unit=product.unit,
                price=product.price,
                total_price=product.price * quantity,
            )
            self.items.append(item)
        else:
            item.name = product.name
            item.quantity += quantity
            item.unit = product.unit
            item.price = product.price
            item.total_price = product.price * item.quantity
        return item


class FakeProductRepository:
    def __init__(self, products) -> None:
        self.products = products

    async def get_by_ids(self, *, session, product_ids: list[int], for_update: bool = False):
        return [product for product in self.products if product.id in product_ids]

    async def release_stock(self, *, session, products_by_id: dict, order_items: list):
        products = []
        for item in order_items:
            product = products_by_id[item.product_id]
            product.stock_quantity += item.quantity
            products.append(product)
        return products


class FakeAddressRepository:
    def __init__(self, address) -> None:
        self.address = address
        if address is not None:
            for field, value in {"city": "Москва", "street": "Контрольная", "house": "7", "apartment": None}.items():
                if not hasattr(address, field):
                    setattr(address, field, value)

    async def get_by_id(self, *, session, address_id: int):
        return self.address if self.address and self.address.id == address_id else None


class FakePickupPointRepository:
    def __init__(self, pickup_point) -> None:
        self.pickup_point = pickup_point
        if pickup_point is not None and not hasattr(pickup_point, "is_deleted"):
            pickup_point.is_deleted = False

    async def get_by_id(self, *, session, pickup_point_id: int):
        return self.pickup_point if self.pickup_point and self.pickup_point.id == pickup_point_id else None


class FakePromoCodeRepository:
    def __init__(self, promo_code=None) -> None:
        self.promo_code = promo_code

    async def get_by_id(
        self, *, session, promo_code_id: int, for_update: bool = False, check_store_settings: bool = False,
    ):
        assert check_store_settings or for_update
        return self.promo_code if self.promo_code and self.promo_code.id == promo_code_id else None


class FakePromoCodeUsageRepository:
    def __init__(self) -> None:
        self.created = False
        self.cancelled = False

    async def count_by_code(self, *, session, promo_code_id: int) -> int:
        return 0

    async def count_by_user_and_code(self, *, session, user_id: int, promo_code_id: int) -> int:
        return 0

    async def create(self, *, session, promo_code_id: int, user_id: int, order_id: int | None = None, status: str):
        self.created = True
        return SimpleNamespace(id=1, promo_code_id=promo_code_id, user_id=user_id, order_id=order_id, status=status)

    async def cancel_by_order_id(self, *, session, order_id: int) -> None:
        self.cancelled = True


class FakeOrderRepository:
    def __init__(self, *, fail_create: bool = False) -> None:
        self.order = None
        self.fail_create = fail_create

    async def create(self, *, session, **data):
        if self.fail_create:
            raise RuntimeError("boom")
        self.order = SimpleNamespace(id=101, created_date=datetime(2026, 5, 18), **data)
        return self.order


class FakeOrderDetailRepository:
    def __init__(self, order=None) -> None:
        self.order = order
        self.requested_order_id = None

    async def get_by_id(self, *, session, order_id: int, for_update=False):
        self.requested_order_id = order_id
        return self.order if self.order is not None and self.order.id == order_id else None

    async def update_status(self, *, session, order, status: str):
        order.status = status
        return order

    async def get_status_by_id(self, *, session, order_id: int):
        self.requested_order_id = order_id
        return self.order if self.order is not None and self.order.id == order_id else None


class FakeMyOrderRepository:
    def __init__(self, orders=None) -> None:
        self.orders = orders if orders is not None else [
            build_short_order(order_id=101, user_id=1, created_at=datetime(2026, 5, 18)),
            build_short_order(order_id=102, user_id=1, status="completed", payment_status="paid", delivery_type="pickup", created_at=datetime(2026, 5, 17)),
            build_short_order(order_id=103, user_id=2, created_at=datetime(2026, 5, 19)),
        ]
        self.requested_user_id = None

    async def get_by_user_id(self, *, session, user_id: int, query: OrderMyListQueryParams):
        self.requested_user_id = user_id
        orders = self._filter(user_id=user_id, query=query)
        orders.sort(key=lambda order: order.created_at, reverse=True)
        return orders[query.offset : query.offset + query.limit]

    async def count_by_user_id(self, *, session, user_id: int, query: OrderMyListQueryParams | None = None):
        return len(self._filter(user_id=user_id, query=query))

    def _filter(self, *, user_id: int, query: OrderMyListQueryParams | None):
        orders = [order for order in self.orders if order.user_id == user_id]
        if query is None:
            return orders
        if query.status is not None:
            orders = [order for order in orders if order.status == query.status]
        if query.payment_status is not None:
            orders = [order for order in orders if order.payment_status == query.payment_status]
        if query.delivery_type is not None:
            orders = [order for order in orders if order.delivery_type == query.delivery_type]
        if query.date_from is not None:
            orders = [order for order in orders if order.created_at.date() >= query.date_from]
        if query.date_to is not None:
            orders = [order for order in orders if order.created_at.date() <= query.date_to]
        return orders


class FakeOrderItemRepository:
    def __init__(self) -> None:
        self.items = []

    async def bulk_create(self, *, session, items: list[dict]):
        self.items = items
        return items


class FakeOrderDetailItemRepository:
    def __init__(self, items=None) -> None:
        self.items = items if items is not None else [build_order_item()]

    async def get_by_order_id(self, *, session, order_id: int):
        return self.items


class FakePaymentRepository:
    def __init__(self) -> None:
        self.created = False

    async def create(self, **kwargs):
        self.created = True
        self.provider = kwargs["provider"]
        return SimpleNamespace(**kwargs)


class FakeOrderDetailPaymentRepository:
    def __init__(self, payment=None) -> None:
        self.payment = payment

    async def get_by_order_id(self, *, session, order_id: int):
        return self.payment


class FakeRedisService:
    def __init__(self) -> None:
        self.deleted = []
        self.values = {}

    async def get(self, key: str):
        return self.values.get(key)

    async def set(self, key: str, value, ttl_seconds=None):
        self.values[key] = value

    async def delete(self, key: str) -> None:
        self.deleted.append(key)

    async def delete_by_pattern(self, pattern: str) -> None:
        self.deleted.append(pattern)


class FakeCartCacheService:
    def __init__(self) -> None:
        self.invalidated = False

    async def invalidate_cart(self, *, redis_service, user_id: int) -> None:
        self.invalidated = True

    async def invalidate_summary(self, *, redis_service, user_id: int) -> None:
        self.summary_invalidated = True


class FakeOrderCacheService:
    def __init__(self) -> None:
        self.values = {}
        self.ttls = {}
        self.invalidated = False

    async def get_my_orders(self, *, redis_service, user_id: int, query_hash: str):
        value = self.values.get(f"orders:my:{user_id}:{query_hash}")
        return None if value is None else OrderMyListResponse.model_validate_json(value)

    async def set_my_orders(self, *, redis_service, user_id: int, query_hash: str, response, ttl_seconds: int):
        key = f"orders:my:{user_id}:{query_hash}"
        self.values[key] = response.model_dump_json()
        self.ttls[key] = ttl_seconds

    async def invalidate_my_orders(self, *, redis_service, user_id: int) -> None:
        self.invalidated = True

    async def invalidate_admin_list(self, *, redis_service) -> None:
        self.invalidated = True

    async def get_detail(self, *, redis_service, user_id: int, order_id: int):
        value = self.values.get(f"orders:detail:{user_id}:{order_id}")
        return None if value is None else OrderDetailResponse.model_validate_json(value)

    async def set_detail(self, *, redis_service, user_id: int, order_id: int, response, ttl_seconds: int):
        key = f"orders:detail:{user_id}:{order_id}"
        self.values[key] = response.model_dump_json()
        self.ttls[key] = ttl_seconds

    async def invalidate_detail(self, *, redis_service, user_id: int, order_id: int | None = None) -> None:
        self.invalidated = True

    async def invalidate_order(self, *, redis_service, user_id: int, order_id: int) -> None:
        self.invalidated = True

    async def get_status(self, *, redis_service, user_id: int, order_id: int):
        value = self.values.get(f"orders:status:{user_id}:{order_id}")
        return None if value is None else OrderStatusResponse.model_validate_json(value)

    async def set_status(self, *, redis_service, user_id: int, order_id: int, response, ttl_seconds: int):
        key = f"orders:status:{user_id}:{order_id}"
        self.values[key] = response.model_dump_json()
        self.ttls[key] = ttl_seconds

    async def invalidate_status(self, *, redis_service, user_id: int, order_id: int | None = None) -> None:
        self.invalidated = True


class FakeProfileCacheService:
    def __init__(self) -> None:
        self.orders_invalidated = False
        self.summary_deleted = False

    async def invalidate_orders(self, *, redis_service, user_id: int) -> None:
        self.orders_invalidated = True

    async def delete_summary(self, *, redis_service, user_id: int) -> None:
        self.summary_deleted = True


class FakeProductCacheService:
    def __init__(self) -> None:
        self.invalidated = False

    async def invalidate_by_stock_changes(self, *, redis_service, products: list) -> None:
        self.invalidated = True


class FakeNotificationService:
    def __init__(self) -> None:
        self.notified = False

    async def notify_order_created(self, **kwargs) -> None:
        self.notified = True

    async def notify_order_cancelled(self, **kwargs) -> None:
        self.cancel_notified = True


class FakeEmailService:
    pass


class FakeTelegramService:
    pass


def build_product(
    *,
    product_id: int = 55,
    stock_quantity=Decimal("10"),
    is_active=True,
    is_available=True,
    is_deleted=False,
    price=Decimal("150.00"),
    product_type="weight",
    quantity_step=Decimal("0.5"),
):
    return Product(
        id=product_id,
        name="Яблоки красные",
        slug=f"product-{product_id}",
        preview_image_url="/media/products/yabloki-krasnye.png",
        unit="kg",
        product_type=product_type,
        price=price,
        old_price=Decimal("180.00"),
        stock_quantity=stock_quantity,
        quantity_step=quantity_step,
        min_quantity=quantity_step,
        reserved_quantity=Decimal("0"),
        is_active=is_active,
        is_deleted=is_deleted,
        is_available=is_available,
        category_id=1,
    )


def build_cart_item(quantity=Decimal("2")):
    return SimpleNamespace(
        id=1,
        cart_id=10,
        product_id=55,
        name="Старое название",
        quantity=quantity,
        unit="kg",
        price=Decimal("999.00"),
    )


def build_promo_code(*, is_active=True):
    return SimpleNamespace(
        id=7,
        code="PROMO10",
        discount_type="percent",
        discount_value=Decimal("10"),
        min_order_amount=None,
        usage_limit=None,
        per_user_usage_limit=None,
        applicable_category_id=None,
        applicable_product_id=None,
        allow_discounted_products=True,
        is_active=is_active,
        starts_at=None,
        ends_at=None,
    )


def build_short_order(
    *,
    order_id: int,
    user_id: int,
    status: str = "assembling",
    payment_status: str = "unpaid",
    delivery_type: str = "delivery",
    created_at: datetime,
):
    order = OrderShortResponse(
        id=order_id,
        order_number=f"ORD-{order_id:06d}",
        status=status,
        payment_method="online",
        payment_status=payment_status,
        delivery_type=delivery_type,
        items_count=2,
        final_price=Decimal("100.00"),
        created_at=created_at,
    )
    object.__setattr__(order, "user_id", user_id)
    return order


def build_order_detail(*, user_id: int = 1):
    return SimpleNamespace(
        id=101,
        user_id=user_id,
        order_number="ORD-000101",
        status="assembling",
        payment_method="online",
        payment_status="paid",
        delivery_type="delivery",
        address_id=5,
        pickup_point_id=None,
        customer_name="Иван Иванов",
        customer_phone="+79990000000",
        customer_email="ivan@example.com",
        subtotal=Decimal("270.00"),
        discount_amount=Decimal("45.00"),
        promo_discount_amount=Decimal("100.00"),
        delivery_price=Decimal("250.00"),
        final_price=Decimal("375.00"),
        comment="Позвонить за 10 минут",
        created_date=datetime(2026, 5, 12, 10, 0, 0),
        updated_date=datetime(2026, 5, 12, 11, 0, 0),
        external_1c_id="secret",
        sync_error="secret",
        internal_comment="secret",
        manager_id=7,
        sync_status="sent",
    )


def build_order_item():
    return SimpleNamespace(
        id=1,
        product_id=55,
        product_name="Яблоки красные",
        product_slug="yabloki-krasnye",
        quantity=Decimal("1.5"),
        unit="kg",
        product_type="weight",
        price=Decimal("150.00"),
        old_price=Decimal("180.00"),
        discount_amount=Decimal("45.00"),
        total_price=Decimal("270.00"),
        final_price=Decimal("225.00"),
    )


async def execute_create_order(
    *,
    contact=None,
    expected_delivery_price=None,
    delivery_type="delivery",
    payment_method="on_delivery",
    items=None,
    product=None,
    cart=None,
    address=None,
    pickup_point=None,
    promo_code=None,
    fail_create=False,
    delivery_cache_service=None,
    delivery_settings=None,
    store_settings=None,
    delivery_zone_repository=None,
    user=None,
    use_points=0,
    loyalty_service=None,
    loyalty_repository=None,
    user_ip=None,
    user_agent=None,
    accepted_terms_version=None,
    delivery_date=None,
    time_slot=None,
    preorder_at=None,
    has_intervals=False,
):
    user = SimpleNamespace(id=1, is_active=True, is_deleted=False, is_phone_verified=True, role=UserRole.CUSTOMER) if user is None else user
    items = [build_cart_item()] if items is None else items
    product = build_product() if product is None else product
    cart = SimpleNamespace(id=10, user_id=1, promo_code_id=None if promo_code is None else promo_code.id) if cart is None else cart
    cart.store_id = 1
    address = SimpleNamespace(id=5, user_id=1, is_deleted=False) if address is None else address
    if pickup_point is None:
        pickup_point = SimpleNamespace(id=1, is_active=True, is_deleted=False, working_hours="24/7")
    commiter = FakeCommiter()
    cart_item_repository = FakeCartItemRepository(items)
    order_repository = FakeOrderRepository(fail_create=fail_create)
    order_repository.count_orders_by_time_slot = AsyncMock(return_value=0)
    order_item_repository = FakeOrderItemRepository()
    payment_repository = FakePaymentRepository()
    cart_cache_service = FakeCartCacheService()
    order_cache_service = FakeOrderCacheService()
    profile_cache_service = FakeProfileCacheService()
    product_cache_service = FakeProductCacheService()
    notification_service = FakeNotificationService()
    promo_code_usage_repository = FakePromoCodeUsageRepository()
    redis_service = FakeRedisService()
    response = await OrderService().create_order(
        session=product_session([product], store_id=1),
        commiter=commiter,
        redis_service=redis_service,
        user=user,
        data=OrderCreateRequest(
            expected_delivery_price=expected_delivery_price,
            delivery_type=delivery_type,
            payment_method=payment_method,
            delivery_date=delivery_date,
            preorder_at=preorder_at,
            delivery_time_slot_id=time_slot.id if time_slot is not None else None,
            address_id=5 if delivery_type == "delivery" else None,
            pickup_point_id=1 if delivery_type == "pickup" else None,
            customer_name="Иван Иванов",
            customer_phone="+79990000000",
            **({"customer_email": "ivan@example.com"} if contact is None else contact),
            use_points=use_points,
        ),
        cart_repository=FakeCartRepository(cart),
        cart_item_repository=cart_item_repository,
        product_repository=FakeProductRepository([product]),
        address_repository=FakeAddressRepository(address),
        pickup_point_repository=FakePickupPointRepository(pickup_point),
        promo_code_repository=FakePromoCodeRepository(promo_code),
        promo_code_usage_repository=promo_code_usage_repository,
        order_repository=order_repository,
        order_item_repository=order_item_repository,
        payment_repository=payment_repository,
        cart_calculator_service=CartCalculatorService(),
        stock_service=StockService(),
        promo_code_service=PromoCodeService(),
        delivery_service=DeliveryService(),
        settings_repository=FakeSettingsRepository(store_settings),
        delivery_settings_repository=FakeDeliverySettingsRepository(delivery_settings or SimpleNamespace(delivery_enabled=True, pickup_enabled=True, has_time_slots=True, min_order_amount=Decimal("0"), base_price=Decimal("250.00"), free_from_amount=Decimal("3000.00"))),
        delivery_zone_repository=delivery_zone_repository or FakeDeliveryZoneRepository(),
        delivery_zone_service=DeliveryZoneService(),
        delivery_cache_service=delivery_cache_service or DeliveryCacheService(),
        delivery_time_slot_service=DeliveryTimeSlotService() if time_slot is not None else None,
        delivery_time_slot_repository=SimpleNamespace(
            get_by_id=AsyncMock(return_value=time_slot),
            has_intervals=AsyncMock(return_value=has_intervals or time_slot is not None),
        ),
        payment_service=PaymentService(),
        cart_cache_service=cart_cache_service,
        order_cache_service=order_cache_service,
        profile_cache_service=profile_cache_service,
        product_cache_service=product_cache_service,
        one_c_integration_service=OneCIntegrationService(),
        notification_service=notification_service,
        email_service=FakeEmailService(),
        telegram_service=FakeTelegramService(),
        loyalty_service=loyalty_service,
        loyalty_repository=loyalty_repository,
        user_ip=user_ip,
        user_agent=user_agent,
        accepted_terms_version=accepted_terms_version,
    )
    return SimpleNamespace(
        response=response,
        product=product,
        commiter=commiter,
        cart_item_repository=cart_item_repository,
        order_repository=order_repository,
        order_item_repository=order_item_repository,
        payment_repository=payment_repository,
        cart_cache_service=cart_cache_service,
        order_cache_service=order_cache_service,
        profile_cache_service=profile_cache_service,
        product_cache_service=product_cache_service,
        notification_service=notification_service,
        promo_code_usage_repository=promo_code_usage_repository,
        redis_service=redis_service,
    )


async def execute_get_my_orders(*, order_repository=None, order_cache_service=None, query=None):
    return await OrderService().get_my_orders(
        session=SimpleNamespace(info={}),
        redis_service=FakeRedisService(),
        user=SimpleNamespace(id=1, is_active=True, is_deleted=False),
        query=query or OrderMyListQueryParams(),
        order_repository=order_repository or FakeMyOrderRepository(),
        order_cache_service=order_cache_service or FakeOrderCacheService(),
    )


async def execute_get_order_detail(
    *,
    pickup_point=None,
    order=None,
    order_cache_service=None,
    order_repository=None,
    product_repository=None,
    time_slot=None,
    address=None,
):
    return await OrderService().get_order_detail(
        session=SimpleNamespace(info={}),
        redis_service=FakeRedisService(),
        user=SimpleNamespace(id=1, is_active=True, is_deleted=False),
        order_id=101,
        order_repository=order_repository or FakeOrderDetailRepository(order or build_order_detail()),
        order_item_repository=FakeOrderDetailItemRepository(),
        address_repository=FakeAddressRepository(
            address or SimpleNamespace(
                id=5,
                city="Москва",
                street="Тверская",
                house="10",
                apartment="15",
                comment="Позвонить за 10 минут",
            ),
        ),
        pickup_point_repository=FakePickupPointRepository(pickup_point),
        payment_repository=FakeOrderDetailPaymentRepository(
            SimpleNamespace(id=9, amount=Decimal("375.00"), status="paid", payment_url=None),
        ),
        order_cache_service=order_cache_service or FakeOrderCacheService(),
        product_repository=product_repository,
        delivery_time_slot_repository=SimpleNamespace(get_by_id=AsyncMock(return_value=time_slot)),
    )


@pytest.mark.asyncio
async def test_order_detail_includes_selected_pickup_address():
    order = build_order_detail()
    order.delivery_type = "pickup"
    order.pickup_point_id = 5
    point = SimpleNamespace(id=5, name="Магазин", city="Кизляр", address="Тестовая, 9")
    response = await execute_get_order_detail(order=order, pickup_point=point)
    assert response.pickup_point.model_dump() == {
        "id": 5, "name": "Магазин", "city": "Кизляр", "address": "Тестовая, 9",
    }
    assert response.address is None


async def execute_get_order_status(*, order=None, order_cache_service=None, order_repository=None):
    return await OrderService().get_order_status(
        session=SimpleNamespace(info={}),
        redis_service=FakeRedisService(),
        user=SimpleNamespace(id=1, is_active=True, is_deleted=False),
        order_id=101,
        order_repository=order_repository or FakeOrderDetailRepository(order or build_order_detail()),
        order_cache_service=order_cache_service or FakeOrderCacheService(),
    )


async def execute_repeat_order(
    *,
    order="default",
    order_items=None,
    products=None,
    replace_cart: bool = False,
    cart_items=None,
):
    order = build_order_detail() if order == "default" else order
    cart_repository = FakeCartRepository(SimpleNamespace(id=10, user_id=1, promo_code_id=7))
    cart_item_repository = FakeCartItemRepository(cart_items or [])
    cart_cache_service = FakeCartCacheService()
    response = await OrderService().repeat_order(
        session=SimpleNamespace(info={}),
        redis_service=FakeRedisService(),
        user=SimpleNamespace(id=1, is_active=True, is_deleted=False),
        order_id=101,
        data=RepeatOrderRequest(replace_cart=replace_cart),
        order_repository=FakeOrderDetailRepository(order),
        order_item_repository=FakeOrderDetailItemRepository(order_items if order_items is not None else [build_order_item()]),
        product_repository=FakeProductRepository(products if products is not None else [build_product()]),
        cart_repository=cart_repository,
        cart_item_repository=cart_item_repository,
        promo_code_repository=FakePromoCodeRepository(),
        cart_service=CartService(),
        cart_cache_service=cart_cache_service,
        cart_calculator_service=CartCalculatorService(),
    )
    return SimpleNamespace(
        response=response,
        cart_repository=cart_repository,
        cart_item_repository=cart_item_repository,
        cart_cache_service=cart_cache_service,
    )


async def execute_cancel_order(
    *,
    order="default",
    fail_update=False,
    payment=None,
    history_repository=None,
    commiter=None,
    payment_service=None,
):
    order = build_order_detail() if order == "default" else order
    if order is not None and payment is None:
        order.payment_status = "unpaid"
    product = build_product(stock_quantity=Decimal("8"))
    promo_usage_repository = FakePromoCodeUsageRepository()
    commiter = commiter or FakeCommiter()
    history_repository = history_repository or SimpleNamespace(create=AsyncMock())
    order_repository = FakeOrderDetailRepository(order)
    if fail_update:
        async def broken_update_status(*, session, order, status: str):
            raise RuntimeError("boom")
        order_repository.update_status = broken_update_status
    order_cache_service = FakeOrderCacheService()
    profile_cache_service = FakeProfileCacheService()
    product_cache_service = FakeProductCacheService()
    cart_cache_service = FakeCartCacheService()
    notification_service = FakeNotificationService()
    response = await OrderService().cancel_order(
        session=SimpleNamespace(info={}),
        commiter=commiter,
        redis_service=FakeRedisService(),
        user=SimpleNamespace(id=1, is_active=True, is_deleted=False),
        order_id=101,
        data=OrderCancelRequest(reason=" Передумал "),
        order_repository=order_repository,
        order_status_history_repository=history_repository,
        order_item_repository=FakeOrderDetailItemRepository(),
        product_repository=FakeProductRepository([product]),
        promo_code_usage_repository=promo_usage_repository,
        payment_repository=FakeOrderDetailPaymentRepository(payment),
        stock_service=StockService(),
        promo_code_service=PromoCodeService(),
        payment_service=payment_service or PaymentService(),
        order_cache_service=order_cache_service,
        profile_cache_service=profile_cache_service,
        product_cache_service=product_cache_service,
        cart_cache_service=cart_cache_service,
        one_c_integration_service=OneCIntegrationService(),
        notification_service=notification_service,
        email_service=FakeEmailService(),
        telegram_service=FakeTelegramService(),
    )
    return SimpleNamespace(
        response=response,
        order=order,
        history_repository=history_repository,
        product=product,
        promo_usage_repository=promo_usage_repository,
        commiter=commiter,
        order_cache_service=order_cache_service,
        profile_cache_service=profile_cache_service,
        product_cache_service=product_cache_service,
        cart_cache_service=cart_cache_service,
        notification_service=notification_service,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("method, price", [("pickup", "0"), ("delivery", "250.00")])
async def test_order_checks_delivery_price_before_reservation(method, price):
    product = build_product()
    stock = product.stock_quantity, product.reserved_quantity
    with pytest.raises(OrderDeliveryPriceChangedError):
        await execute_create_order(product=product, delivery_type=method, expected_delivery_price="199")
    assert (product.stock_quantity, product.reserved_quantity) == stock
    result = await execute_create_order(product=product, delivery_type=method, expected_delivery_price=price)
    assert result.response.delivery_price == Decimal(price)


@pytest.mark.asyncio
@pytest.mark.parametrize("contact,verified,phone,expected", [
    ({}, True, "+79990000000", "profile@example.com"),
    ({}, False, "+79990000000", None),
    ({}, True, "+79990000001", None),
    ({"customer_email": None}, True, "+79990000000", None),
    ({"customer_email": "recipient@example.com"}, True, "+79990000000", "recipient@example.com"),
])
async def test_order_contact_preserves_checkout_choice(contact, verified, phone, expected):
    user = SimpleNamespace(id=1, is_active=True, is_deleted=False, is_phone_verified=True,
                           role=UserRole.CUSTOMER, email="profile@example.com", phone=phone, is_email_verified=verified)
    result = await execute_create_order(user=user, contact=contact)
    assert result.order_repository.order.customer_email == expected


@pytest.mark.asyncio
async def test_create_order_delivery_success() -> None:
    result = await execute_create_order()
    assert result.response.delivery_type == "delivery"
    assert result.response.delivery_price == Decimal("250.00")
    assert result.order_repository.order.delivery_zone_id == 1


@pytest.mark.asyncio
async def test_create_order_without_phone_verification_raises_error() -> None:
    with pytest.raises(PhoneVerificationRequiredError):
        await execute_create_order(
            user=SimpleNamespace(id=1, is_active=True, is_deleted=False, is_phone_verified=False, role=UserRole.CUSTOMER),
            delivery_type="delivery",
            payment_method="on_delivery",
        )


@pytest.mark.asyncio
async def test_create_order_invalidates_time_slots_cache() -> None:
    result = await execute_create_order(delivery_cache_service=DeliveryCacheService())

    assert "delivery:time_slots:*" in result.redis_service.deleted


@pytest.mark.asyncio
async def test_create_order_pickup_success() -> None:
    result = await execute_create_order(delivery_type="pickup")
    assert result.response.delivery_type == "pickup"
    assert result.order_repository.order.delivery_zone_id is None
    assert result.response.delivery_price == Decimal("0")


@pytest.mark.asyncio
async def test_create_order_online_payment_success() -> None:
    result = await execute_create_order(
        payment_method="online",
        store_settings=SimpleNamespace(
            maintenance_mode=False, online_payment_enabled=True, payment_provider="robokassa",
        ),
    )
    assert result.response.status == "pending_payment"
    assert result.response.payment_url is None
    assert result.payment_repository.created is True
    assert result.payment_repository.provider == "robokassa"


@pytest.mark.asyncio
async def test_create_order_on_delivery_success() -> None:
    result = await execute_create_order(payment_method="on_delivery")
    assert result.response.status == "new"
    assert result.response.payment_url is None


@pytest.mark.asyncio
async def test_create_order_empty_cart_error() -> None:
    with pytest.raises(CartEmptyError):
        await execute_create_order(items=[])


@pytest.mark.asyncio
@pytest.mark.parametrize("available, stock", [(False, "10"), (True, "0")])
async def test_create_order_unavailable_product_error(available, stock) -> None:
    product = build_product(is_available=available, stock_quantity=Decimal(stock))
    with pytest.raises(OrderUnavailableItemsError) as error:
        await execute_create_order(product=product)
    assert error.value.items == [{
        "product_id": product.id, "name": product.name, "reason": "Нет в наличии в выбранном магазине",
        "requested_quantity": Decimal("2"), "available_quantity": Decimal("0"),
    }]


@pytest.mark.asyncio
async def test_unavailable_line_blocks_entire_order_and_preserves_other_items() -> None:
    product = build_product()
    missing = build_cart_item()
    missing.product_id = 56
    missing.id = 2
    items = [build_cart_item(), missing]
    with pytest.raises(OrderUnavailableItemsError) as error:
        await execute_create_order(items=items, product=product)
    assert [issue["product_id"] for issue in error.value.items] == [56]
    assert error.value.items[0]["available_quantity"] == 0
    assert product.stock_quantity == 10
    assert [item.product_id for item in items] == [55, 56]


@pytest.mark.asyncio
async def test_create_order_insufficient_stock_error() -> None:
    with pytest.raises(OrderUnavailableItemsError) as error:
        await execute_create_order(product=build_product(stock_quantity=Decimal("1")))
    assert error.value.items[0]["requested_quantity"] == 2
    assert error.value.items[0]["available_quantity"] == 1


@pytest.mark.asyncio
async def test_create_order_address_access_denied_error() -> None:
    with pytest.raises(OrderAddressAccessDeniedError):
        await execute_create_order(address=SimpleNamespace(id=5, user_id=2, is_deleted=False))


@pytest.mark.asyncio
async def test_create_order_inactive_pickup_point_error() -> None:
    with pytest.raises(OrderPickupPointInactiveError):
        await execute_create_order(delivery_type="pickup", pickup_point=SimpleNamespace(id=1, is_active=False))


@pytest.mark.asyncio
async def test_create_order_promo_code_applied() -> None:
    result = await execute_create_order(promo_code=build_promo_code())
    assert result.response.promo_discount_amount == Decimal("30.0000")
    assert result.promo_code_usage_repository.created is True


@pytest.mark.asyncio
async def test_create_order_invalid_promo_code_error() -> None:
    with pytest.raises(OrderPromoCodeInvalidError):
        await execute_create_order(promo_code=build_promo_code(is_active=False))


@pytest.mark.asyncio
async def test_order_promo_minimum_uses_current_total_after_product_discounts():
    promo = build_promo_code()
    promo.min_order_amount = Decimal("330")
    with pytest.raises(OrderPromoCodeInvalidError):
        await execute_create_order(promo_code=promo)


@pytest.mark.asyncio
async def test_order_accepts_promo_at_exact_net_minimum_and_respects_maximum():
    promo = build_promo_code()
    promo.min_order_amount = Decimal("300")
    promo.discount_value = Decimal("50")
    promo.max_discount_amount = Decimal("20")
    result = await execute_create_order(promo_code=promo)
    assert result.response.promo_discount_amount == Decimal("20")
    assert result.response.final_price == result.response.subtotal - result.response.discount_amount - result.response.promo_discount_amount + result.response.delivery_price


@pytest.mark.asyncio
async def test_create_order_items_snapshot_current_product_values() -> None:
    result = await execute_create_order()
    order_item = result.order_item_repository.items[0]
    assert order_item["product_name"] == "Яблоки красные"
    assert order_item["price"] == Decimal("150.00")


@pytest.mark.asyncio
async def test_create_order_clears_cart_and_invalidates_cache() -> None:
    result = await execute_create_order()
    assert result.cart_item_repository.cleared is True
    assert result.cart_cache_service.invalidated is True
    assert result.profile_cache_service.orders_invalidated is True
    assert result.profile_cache_service.summary_deleted is True
    assert result.product_cache_service.invalidated is True
    assert result.order_cache_service.invalidated is True


@pytest.mark.asyncio
async def test_create_order_marks_pending_sync_and_reserves_stock() -> None:
    result = await execute_create_order()
    assert result.order_repository.order.sync_status == "pending"
    assert result.product.stock_quantity == Decimal("8")


@pytest.mark.asyncio
@pytest.mark.parametrize("payment_method,flags,error_class", [
    ("on_delivery", {"maintenance_mode": True}, OrderMaintenanceError),
    ("online", {"maintenance_mode": True}, OrderMaintenanceError),
    ("on_delivery", {"pay_on_delivery_enabled": False}, OrderPaymentMethodUnavailableError),
    ("online", {"online_payment_enabled": False}, OrderPaymentMethodUnavailableError),
    ("sbp", {"online_payment_enabled": False}, OrderPaymentMethodUnavailableError),
])
async def test_checkout_operating_flags_reject_orders_before_reserving_stock(payment_method, flags, error_class):
    store_settings = SimpleNamespace(maintenance_mode=False, online_payment_enabled=True, pay_on_delivery_enabled=True)
    for field, value in flags.items():
        setattr(store_settings, field, value)
    product = build_product()
    original_stock = product.stock_quantity
    with pytest.raises(error_class):
        await execute_create_order(payment_method=payment_method, product=product, store_settings=store_settings)
    assert product.stock_quantity == original_stock


@pytest.mark.asyncio
async def test_disabling_online_payments_keeps_pay_on_delivery_available():
    result = await execute_create_order(store_settings=SimpleNamespace(
        maintenance_mode=False, online_payment_enabled=False, pay_on_delivery_enabled=True,
    ))
    assert result.commiter.committed
    assert result.response.payment_method == "on_delivery"


@pytest.mark.asyncio
async def test_create_order_rolls_back_on_error() -> None:
    commiter = FakeCommiter()
    with pytest.raises(RuntimeError):
        await OrderService().create_order(
            session=product_session([build_product()], store_id=1),
            commiter=commiter,
            redis_service=FakeRedisService(),
            user=SimpleNamespace(id=1, is_active=True, is_deleted=False, is_phone_verified=True, role=UserRole.CUSTOMER),
            data=OrderCreateRequest(
                delivery_type="delivery",
                payment_method="on_delivery",
                address_id=5,
                customer_name="Иван Иванов",
                customer_phone="+79990000000",
            ),
            cart_repository=FakeCartRepository(SimpleNamespace(id=10, user_id=1, promo_code_id=None, store_id=1)),
            cart_item_repository=FakeCartItemRepository([build_cart_item()]),
            product_repository=FakeProductRepository([build_product()]),
            address_repository=FakeAddressRepository(SimpleNamespace(id=5, user_id=1, is_deleted=False)),
            pickup_point_repository=FakePickupPointRepository(SimpleNamespace(id=1, is_active=True, is_deleted=False, working_hours="24/7")),
            promo_code_repository=FakePromoCodeRepository(),
            promo_code_usage_repository=FakePromoCodeUsageRepository(),
            order_repository=FakeOrderRepository(fail_create=True),
            order_item_repository=FakeOrderItemRepository(),
            payment_repository=FakePaymentRepository(),
            cart_calculator_service=CartCalculatorService(),
            stock_service=StockService(),
            promo_code_service=PromoCodeService(),
            delivery_service=DeliveryService(),
            settings_repository=FakeSettingsRepository(),
            delivery_cache_service=DeliveryCacheService(),
            delivery_settings_repository=FakeDeliverySettingsRepository(SimpleNamespace(delivery_enabled=True, pickup_enabled=True, min_order_amount=Decimal("0"), base_price=Decimal("250.00"), free_from_amount=Decimal("3000.00"))),
            delivery_zone_repository=FakeDeliveryZoneRepository(),
            delivery_zone_service=DeliveryZoneService(),
            payment_service=PaymentService(),
            cart_cache_service=FakeCartCacheService(),
            order_cache_service=FakeOrderCacheService(),
            profile_cache_service=FakeProfileCacheService(),
            product_cache_service=FakeProductCacheService(),
            one_c_integration_service=OneCIntegrationService(),
            notification_service=FakeNotificationService(),
            email_service=FakeEmailService(),
            telegram_service=FakeTelegramService(),
        )
    assert commiter.rolled_back is True


@pytest.mark.asyncio
async def test_get_my_orders_success() -> None:
    response = await execute_get_my_orders()
    assert response.total == 2
    assert response.page == 1
    assert response.limit == 20
    assert response.pages == 1
    assert [order.id for order in response.items] == [101, 102]


@pytest.mark.asyncio
async def test_get_my_orders_from_redis_cache_success() -> None:
    cache = FakeOrderCacheService()
    query = OrderMyListQueryParams()
    cached_response = OrderMyListResponse(
        items=[build_short_order(order_id=201, user_id=1, created_at=datetime(2026, 5, 18))],
        total=1,
        page=1,
        limit=20,
        pages=1,
    )
    cache.values[f"orders:my:1:{build_query_hash(query.model_dump())}"] = cached_response.model_dump_json()
    repository = FakeMyOrderRepository()
    response = await execute_get_my_orders(order_repository=repository, order_cache_service=cache, query=query)
    assert [order.id for order in response.items] == [201]
    assert repository.requested_user_id is None


@pytest.mark.asyncio
async def test_get_my_orders_current_user_only() -> None:
    repository = FakeMyOrderRepository()
    response = await execute_get_my_orders(order_repository=repository)
    assert repository.requested_user_id == 1
    assert [order.id for order in response.items] == [101, 102]


@pytest.mark.asyncio
async def test_get_my_orders_filters() -> None:
    response = await execute_get_my_orders(query=OrderMyListQueryParams(status="completed"))
    assert [order.id for order in response.items] == [102]
    response = await execute_get_my_orders(query=OrderMyListQueryParams(payment_status="paid"))
    assert [order.id for order in response.items] == [102]
    response = await execute_get_my_orders(query=OrderMyListQueryParams(delivery_type="pickup"))
    assert [order.id for order in response.items] == [102]


@pytest.mark.asyncio
async def test_get_my_orders_date_filter_pagination_and_sorting() -> None:
    response = await execute_get_my_orders(
        query=OrderMyListQueryParams(
            date_from=datetime(2026, 5, 17).date(),
            date_to=datetime(2026, 5, 18).date(),
            page=2,
            limit=1,
        ),
    )
    assert response.total == 2
    assert response.pages == 2
    assert [order.id for order in response.items] == [102]


@pytest.mark.asyncio
async def test_get_my_orders_response_is_cached() -> None:
    cache = FakeOrderCacheService()
    query = OrderMyListQueryParams(status="assembling")
    await execute_get_my_orders(order_cache_service=cache, query=query)
    key = f"orders:my:1:{build_query_hash(query.model_dump())}"
    assert key in cache.values
    assert cache.ttls[key] == 60


@pytest.mark.asyncio
async def test_get_my_orders_without_access_token() -> None:
    with pytest.raises(HTTPException) as exc_info:
        await resolve_access_token(authorization=None, redis_service=FakeRedisService())
    assert exc_info.value.status_code == 401


def test_get_my_orders_invalid_query_params() -> None:
    with pytest.raises(ValidationError):
        OrderMyListQueryParams(delivery_type="courier")


@pytest.mark.asyncio
async def test_get_order_detail_success() -> None:
    response = await execute_get_order_detail()
    assert response.id == 101
    assert response.address is not None
    assert response.address.city == "Москва"
    assert response.payment is not None
    assert response.payment.status == "paid"


@pytest.mark.asyncio
async def test_get_order_detail_from_cache_success() -> None:
    cache = FakeOrderCacheService()
    cached = await execute_get_order_detail()
    cache.values["orders:detail:1:101"] = cached.model_dump_json()
    repository = FakeOrderDetailRepository(None)
    response = await execute_get_order_detail(order_cache_service=cache, order_repository=repository)
    assert response.id == 101
    assert repository.requested_order_id is None


@pytest.mark.asyncio
async def test_get_order_detail_access_denied() -> None:
    with pytest.raises(OrderAccessDeniedError):
        await execute_get_order_detail(order=build_order_detail(user_id=2))


@pytest.mark.asyncio
async def test_get_order_detail_not_found() -> None:
    with pytest.raises(OrderNotFoundError):
        await execute_get_order_detail(order_repository=FakeOrderDetailRepository(None))


@pytest.mark.asyncio
async def test_get_order_detail_items_are_snapshot_and_service_fields_hidden() -> None:
    response = await execute_get_order_detail()
    assert response.items[0].product_name == "Яблоки красные"
    assert response.items[0].price == Decimal("150.00")
    dumped = response.model_dump()
    assert "external_1c_id" not in dumped
    assert "sync_error" not in dumped
    assert "internal_comment" not in dumped
    assert "manager_id" not in dumped


@pytest.mark.asyncio
async def test_get_order_detail_includes_preview_image_url() -> None:
    class FakeProductRepo:
        async def get_by_ids(self, *, session, product_ids):
            return [SimpleNamespace(id=55, preview_image_url="https://images.unsplash.com/test.jpg")]

    response = await execute_get_order_detail(product_repository=FakeProductRepo())
    assert response.items[0].preview_image_url == "https://images.unsplash.com/test.jpg"


@pytest.mark.asyncio
async def test_get_order_detail_response_is_cached() -> None:
    cache = FakeOrderCacheService()
    await execute_get_order_detail(order_cache_service=cache)
    assert "orders:detail:1:101" in cache.values
    assert cache.ttls["orders:detail:1:101"] == 60


@pytest.mark.asyncio
async def test_cancel_order_new_success() -> None:
    order = build_order_detail()
    order.status = "new"
    result = await execute_cancel_order(order=order)
    assert result.response.message == "Заказ отменён"
    assert result.response.order.status == "cancelled"
    assert result.response.order.cancel_reason == "Передумал"


@pytest.mark.asyncio
async def test_cancel_order_pending_payment_success() -> None:
    order = build_order_detail()
    order.status = "pending_payment"
    result = await execute_cancel_order(order=order)
    assert result.response.order.status == "cancelled"


@pytest.mark.asyncio
async def test_cancel_order_access_denied() -> None:
    order = build_order_detail(user_id=2)
    with pytest.raises(OrderAccessDeniedError):
        await execute_cancel_order(order=order)


@pytest.mark.asyncio
async def test_cancel_order_not_found() -> None:
    with pytest.raises(OrderNotFoundError):
        await execute_cancel_order(order=None)


@pytest.mark.asyncio
async def test_cancel_order_already_cancelled_error() -> None:
    order = build_order_detail()
    order.status = "cancelled"
    with pytest.raises(OrderAlreadyCancelledError):
        await execute_cancel_order(order=order)


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["assembling", "delivering"])
async def test_cancel_order_disallowed_status_error(status: str) -> None:
    order = build_order_detail()
    order.status = status
    with pytest.raises(OrderCancellationNotAllowedError):
        await execute_cancel_order(order=order)


@pytest.mark.asyncio
async def test_cancel_order_releases_stock_and_cancels_promo_usage() -> None:
    order = build_order_detail()
    order.status = "new"
    result = await execute_cancel_order(order=order)
    assert result.product.stock_quantity == Decimal("9.5")
    assert result.promo_usage_repository.cancelled is True


@pytest.mark.asyncio
async def test_cancel_order_marks_pending_cancel_for_synced_order() -> None:
    order = build_order_detail()
    order.status = "new"
    order.sync_status = "sent"
    result = await execute_cancel_order(order=order)
    assert result.order.sync_status == "pending_cancel"


def test_active_statuses_cover_checkout_and_fulfillment_until_handover() -> None:
    assert set(ACTIVE_ORDER_STATUSES) & ORDER_STATUSES == ORDER_STATUSES - {"delivered", "completed", "cancelled"}


@pytest.mark.asyncio
async def test_order_cancellation_is_final_if_notification_delivery_fails(monkeypatch) -> None:
    dispatch = AsyncMock(side_effect=TimeoutError("push unavailable"))
    monkeypatch.setattr(FakeNotificationService, "notify_order_cancelled", dispatch)
    order = build_order_detail()
    order.status = "new"
    result = await execute_cancel_order(order=order)

    dispatch.assert_awaited_once()
    assert result.response.order.status == "cancelled"
    assert result.commiter.committed and not result.commiter.rolled_back
    assert result.order_cache_service.invalidated
    assert result.product_cache_service.invalidated
    assert result.profile_cache_service.orders_invalidated


@pytest.mark.asyncio
async def test_cancel_order_invalidates_cache(monkeypatch) -> None:
    order = build_order_detail()
    order.status = "new"
    order.delivery_time_slot_id = 7
    clear_slots = AsyncMock()
    monkeypatch.setattr("source.services.order.DeliveryCacheService.invalidate_time_slots", clear_slots)
    result = await execute_cancel_order(order=order)
    clear_slots.assert_awaited_once()
    assert result.order_cache_service.invalidated is True
    assert result.profile_cache_service.orders_invalidated is True
    assert result.profile_cache_service.summary_deleted is True
    assert result.product_cache_service.invalidated is True
    assert result.cart_cache_service.summary_invalidated is True


@pytest.mark.asyncio
async def test_cancel_order_rolls_back_on_error() -> None:
    order = build_order_detail()
    order.status = "new"
    with pytest.raises(RuntimeError):
        await execute_cancel_order(order=order, fail_update=True)


@pytest.mark.asyncio
@pytest.mark.parametrize(("status", "label", "action"), [
    ("created", "Создан", "cancel"),
    ("paid", "Оплачен", "contact_manager"),
    ("pending", "Ожидает подтверждения", None),
    ("processing", "В обработке", "contact_manager"),
    ("in_progress", "В обработке", "contact_manager"),
    ("in_delivery", "В пути", "contact_manager"),
    ("done", "Выполнен", None),
    ("canceled", "Отменён", "repeat"),
])
async def test_order_status_localizes_historical_records(status, label, action) -> None:
    order = build_order_detail()
    order.status = status
    order.payment_status = "paid" if status == "paid" else "unpaid"
    response = await execute_get_order_status(order=order)
    assert response.status == status
    assert response.status_label == label
    assert (response.next_action.type if response.next_action else None) == action


@pytest.mark.asyncio
@pytest.mark.parametrize("payment_status", ["authorized", "waiting_for_capture", "paid", "partial_refunded"])
async def test_order_status_does_not_offer_direct_cancellation_after_payment(payment_status) -> None:
    order = build_order_detail()
    order.status = "confirmed"
    order.payment_status = payment_status
    response = await execute_get_order_status(order=order)
    assert response.next_action.type == "contact_manager"


@pytest.mark.asyncio
async def test_get_order_status_success() -> None:
    response = await execute_get_order_status()
    assert response.status == "assembling"
    assert response.status_label == "Собирается"
    assert response.payment_status_label == "Оплачен"


@pytest.mark.asyncio
async def test_get_order_status_from_cache_success() -> None:
    cache = FakeOrderCacheService()
    cached = await execute_get_order_status()
    cache.values["orders:status:1:101"] = cached.model_dump_json()
    repository = FakeOrderDetailRepository(None)
    response = await execute_get_order_status(order_cache_service=cache, order_repository=repository)
    assert response.id == 101
    assert repository.requested_order_id is None


@pytest.mark.asyncio
async def test_get_order_status_access_denied() -> None:
    with pytest.raises(OrderAccessDeniedError):
        await execute_get_order_status(order=build_order_detail(user_id=2))


@pytest.mark.asyncio
async def test_get_order_status_not_found() -> None:
    with pytest.raises(OrderNotFoundError):
        await execute_get_order_status(order_repository=FakeOrderDetailRepository(None))


@pytest.mark.asyncio
async def test_get_order_status_next_action_pay_for_pending_payment() -> None:
    order = build_order_detail()
    order.status = "pending_payment"
    order.payment_status = "unpaid"
    response = await execute_get_order_status(order=order)
    assert response.next_action is not None
    assert response.next_action.type == "pay"


@pytest.mark.asyncio
async def test_get_order_status_next_action_null_for_completed() -> None:
    order = build_order_detail()
    order.status = "completed"
    response = await execute_get_order_status(order=order)
    assert response.next_action is None


@pytest.mark.asyncio
async def test_order_cache_invalidate_order_covers_status_cache() -> None:
    cache = FakeOrderCacheService()
    await cache.invalidate_order(redis_service=FakeRedisService(), user_id=1, order_id=101)
    assert cache.invalidated is True


@pytest.mark.asyncio
async def test_get_order_status_response_is_cached() -> None:
    cache = FakeOrderCacheService()
    await execute_get_order_status(order_cache_service=cache)
    assert "orders:status:1:101" in cache.values
    assert cache.ttls["orders:status:1:101"] == 30


@pytest.mark.asyncio
async def test_repeat_order_success() -> None:
    result = await execute_repeat_order()
    assert result.response.message == "Товары из заказа добавлены в корзину"
    assert result.response.cart.items[0].product_id == 55


@pytest.mark.asyncio
async def test_repeat_order_replace_cart_false_adds_to_current_cart() -> None:
    existing_item = SimpleNamespace(
        id=1,
        cart_id=10,
        product_id=99,
        name="Груши",
        quantity=Decimal("1"),
        unit="kg",
        price=Decimal("120.00"),
        total_price=Decimal("120.00"),
    )
    result = await execute_repeat_order(cart_items=[existing_item])
    assert {item.product_id for item in result.response.cart.items} == {55, 99}


@pytest.mark.asyncio
async def test_repeat_order_replace_cart_true_clears_cart_and_promo() -> None:
    existing_item = SimpleNamespace(
        id=1,
        cart_id=10,
        product_id=99,
        name="Груши",
        quantity=Decimal("1"),
        unit="kg",
        price=Decimal("120.00"),
        total_price=Decimal("120.00"),
    )
    result = await execute_repeat_order(replace_cart=True, cart_items=[existing_item])
    assert result.cart_item_repository.cleared is True
    assert result.cart_repository.cart.promo_code_id is None
    assert [item.product_id for item in result.response.cart.items] == [55]


@pytest.mark.asyncio
async def test_repeat_order_access_denied() -> None:
    with pytest.raises(OrderAccessDeniedError):
        await execute_repeat_order(order=build_order_detail(user_id=2))


@pytest.mark.asyncio
async def test_repeat_order_not_found() -> None:
    with pytest.raises(OrderNotFoundError):
        await execute_repeat_order(order=None)


@pytest.mark.asyncio
async def test_repeat_order_without_items() -> None:
    with pytest.raises(OrderItemsNotFoundError):
        await execute_repeat_order(order_items=[])


@pytest.mark.asyncio
async def test_repeat_order_unavailable_product_goes_to_warnings() -> None:
    order_items = [
        build_order_item(),
        SimpleNamespace(**{**build_order_item().__dict__, "product_id": 77, "product_name": "Молоко"}),
    ]
    products = [build_product(), build_product(product_id=77, is_available=False)]
    result = await execute_repeat_order(order_items=order_items, products=products)
    assert [item.product_id for item in result.response.cart.items] == [55]
    assert result.response.warnings[0].product_id == 77


@pytest.mark.asyncio
async def test_repeat_weighed_order_explains_rounding_without_claiming_a_shortage():
    item = build_order_item()
    item.quantity = Decimal("1.450")
    product = build_product(stock_quantity=Decimal("7.075"), quantity_step=Decimal("0.100"))
    product.min_quantity = Decimal("0.500")
    result = await execute_repeat_order(order_items=[item], products=[product])
    warning = result.response.warnings[0]
    assert result.response.cart.items[0].quantity == warning.added_quantity == Decimal("1.4")
    assert warning.requested_quantity == Decimal("1.45")
    assert warning.reason == "Шаг заказа — 0,1 кг"
    assert warning.unit == "кг"


@pytest.mark.asyncio
async def test_repeat_order_insufficient_stock_warning_and_partial_quantity() -> None:
    item = build_order_item()
    item.quantity = Decimal("5")
    result = await execute_repeat_order(order_items=[item], products=[build_product(stock_quantity=Decimal("2.5"))])
    assert result.response.cart.items[0].quantity == Decimal("2.5")
    assert result.response.warnings[0].requested_quantity == Decimal("5")
    assert result.response.warnings[0].added_quantity == Decimal("2.5")


@pytest.mark.asyncio
async def test_repeat_order_uses_actual_product_price_not_old_snapshot_price() -> None:
    item = build_order_item()
    item.price = Decimal("999.00")
    result = await execute_repeat_order(order_items=[item], products=[build_product(price=Decimal("150.00"))])
    assert result.response.cart.items[0].price == Decimal("150.00")
    assert result.response.cart.items[0].price != item.price


@pytest.mark.asyncio
async def test_repeat_order_all_items_unavailable() -> None:
    with pytest.raises(RepeatOrderUnavailableError):
        await execute_repeat_order(products=[build_product(is_available=False)])


@pytest.mark.asyncio
async def test_repeat_order_invalidates_cart_cache() -> None:
    result = await execute_repeat_order()
    assert result.cart_cache_service.invalidated is True


@pytest.mark.asyncio
async def test_create_order_on_delivery_requires_phone_verification() -> None:
    unverified_user = SimpleNamespace(id=1, is_active=True, is_deleted=False, is_phone_verified=False, role=UserRole.CUSTOMER)
    with pytest.raises(PhoneVerificationRequiredError):
        await execute_create_order(payment_method="on_delivery", user=unverified_user)


@pytest.mark.asyncio
async def test_create_order_online_payment_allows_unverified_phone() -> None:
    unverified_user = SimpleNamespace(id=1, is_active=True, is_deleted=False, is_phone_verified=False, role=UserRole.CUSTOMER)
    result = await execute_create_order(payment_method="online", user=unverified_user)
    assert result.response.payment_url is None
    assert result.response.status == "pending_payment"


@pytest.mark.asyncio
async def test_create_order_loyalty_points_cannot_cover_delivery() -> None:
    class FakeLoyaltyRepo:
        def __init__(self):
            self.account = SimpleNamespace(balance=1000)

        async def get_or_create_account(self, *, session, user_id, for_update=False):
            return self.account

        async def add_transaction(self, *, session, user_id, amount, transaction_type, description, order_id=None):
            self.account.balance += amount

    class FakeLoyaltyService:
        async def write_off_points(self, *, session, loyalty_repository, commiter, user_id, points_to_spend, order_id, order_number):
            self.order_number = order_number
            account = await loyalty_repository.get_or_create_account(session=session, user_id=user_id, for_update=True)
            deduct = min(account.balance, points_to_spend)
            await loyalty_repository.add_transaction(session=session, user_id=user_id, amount=-deduct, transaction_type="write_off", description="Списание")
            return deduct

    items = [build_cart_item()]
    product = build_product(price=Decimal("200.00"))  # items total = 200 * 1.5 = 300
    loyalty_repo = FakeLoyaltyRepo()
    loyalty_svc = FakeLoyaltyService()
    user = SimpleNamespace(id=1, is_active=True, is_deleted=False, is_phone_verified=True, role=UserRole.CUSTOMER)

    result = await execute_create_order(
        product=product,
        items=items,
        user=user,
        payment_method="online",
        use_points=500,
        loyalty_service=loyalty_svc,
        loyalty_repository=loyalty_repo,
        user_ip="192.168.1.1",
        user_agent="Mozilla/5.0",
        accepted_terms_version="1.0",
    )
    # final_price must have delivery untouched: 1.00 for goods + 250.00 for delivery = 251.00
    assert result.response.final_price == Decimal("251.00")
    created = result.order_repository.order
    assert created.delivery_price == Decimal("250.00")
    assert loyalty_svc.order_number == created.order_number
    assert created.user_ip == "192.168.1.1"
    assert created.user_agent == "Mozilla/5.0"
    assert created.accepted_terms_version == "1.0"


def test_54_fz_fiscal_receipt_subjects() -> None:
    order = SimpleNamespace(delivery_price=Decimal("250.00"))
    order_items = [
        SimpleNamespace(product_name="Молоко", quantity=Decimal("2"), price=Decimal("100.00"), final_price=Decimal("200.00")),
        SimpleNamespace(product_name="Хлеб", quantity=Decimal("1"), price=Decimal("50.00"), final_price=Decimal("50.00")),
    ]
    payment_service = PaymentService()
    fiscal_items = payment_service.build_fiscal_receipt_items(order=order, order_items=order_items)

    assert len(fiscal_items) == 3
    # Goods
    assert fiscal_items[0]["name"] == "Молоко"
    assert fiscal_items[0]["payment_subject"] == 1
    assert fiscal_items[0]["payment_subject_name"] == "ТОВАР"
    assert fiscal_items[1]["name"] == "Хлеб"
    assert fiscal_items[1]["payment_subject"] == 1
    assert fiscal_items[1]["payment_subject_name"] == "ТОВАР"
    # Delivery service
    assert fiscal_items[2]["name"] == "Услуга курьерской доставки"
    assert fiscal_items[2]["payment_subject"] == 4
    assert fiscal_items[2]["payment_subject_name"] == "УСЛУГА"
    assert fiscal_items[2]["total_amount"] == Decimal("250.00")



@pytest.mark.asyncio
async def test_customer_cancellation_records_status_history_and_actor_before_commit():
    order = build_order_detail()
    order.status = 'new'
    result = await execute_cancel_order(order=order)
    assert result.order.cancelled_by_user_id == 1
    result.history_repository.create.assert_awaited_once()
    fields = result.history_repository.create.await_args.kwargs
    assert {key: fields[key] for key in ['order_id', 'old_status', 'status', 'comment', 'changed_by']} == {
        'order_id': order.id, 'old_status': 'new', 'status': 'cancelled', 'comment': 'Передумал', 'changed_by': 1,
    }
    assert result.commiter.committed is True


@pytest.mark.asyncio
async def test_customer_cancellation_rolls_back_when_status_history_cannot_be_saved():
    commiter = FakeCommiter()
    history = SimpleNamespace(create=AsyncMock(side_effect=RuntimeError('history unavailable')))
    order = build_order_detail()
    order.status = 'new'
    with pytest.raises(RuntimeError, match='history unavailable'):
        await execute_cancel_order(order=order, history_repository=history, commiter=commiter)
    assert commiter.rolled_back is True
    assert commiter.committed is False


@pytest.mark.asyncio
@pytest.mark.parametrize("free_from,expected_price", [
    (None, Decimal("37.25")), (Decimal("0"), Decimal("0")),
    (Decimal("300"), Decimal("0")), (Decimal("300.01"), Decimal("37.25")),
    (Decimal("360"), Decimal("37.25")),
])
async def test_order_uses_zone_quote_and_free_threshold_after_product_discounts(free_from, expected_price):
    config = SimpleNamespace(delivery_enabled=True, pickup_enabled=True, min_order_amount=Decimal("0"), base_price=Decimal("17.50"), free_from_amount=free_from)
    zones = FakeDeliveryZoneRepository(SimpleNamespace(id=1, name="Quoted zone", city="Москва", price=Decimal("37.25")))
    result = await execute_create_order(delivery_settings=config, delivery_zone_repository=zones)
    assert result.response.delivery_price == expected_price
    assert result.order_repository.order.delivery_price == expected_price
    assert result.response.final_price == Decimal("300") + expected_price


@pytest.mark.asyncio
@pytest.mark.parametrize("minimum", [Decimal("0"), Decimal("300"), Decimal("300.01")])
async def test_order_uses_configured_minimum_and_preserves_stock_when_below_it(minimum):
    from source.errors.delivery import DeliveryMinOrderAmountError
    config = SimpleNamespace(delivery_enabled=True, pickup_enabled=True, min_order_amount=minimum, base_price=Decimal("17.50"), free_from_amount=None)
    product = build_product()
    if minimum <= Decimal("300"):
        result = await execute_create_order(delivery_settings=config, product=product)
        assert result.response.delivery_price == Decimal("17.50")
    else:
        with pytest.raises(DeliveryMinOrderAmountError) as error:
            await execute_create_order(delivery_settings=config, product=product)
        assert error.value.min_amount == minimum
        assert error.value.current_amount == Decimal("300")
        assert product.stock_quantity == Decimal("10")
        assert product.reserved_quantity == Decimal("0")


@pytest.mark.asyncio
@pytest.mark.parametrize("method", ["delivery", "pickup"])
async def test_order_rejects_disabled_fulfillment_method(method):
    from source.errors.delivery import DeliveryDisabledError
    config = SimpleNamespace(delivery_enabled=method != "delivery", pickup_enabled=method != "pickup", min_order_amount=Decimal("0"), base_price=Decimal("17.50"), free_from_amount=None)
    with pytest.raises(DeliveryDisabledError):
        await execute_create_order(delivery_type=method, delivery_settings=config)


@pytest.mark.asyncio
async def test_order_rejects_addresses_without_a_delivery_zone():
    from source.errors.delivery import DeliveryUnavailableError
    zones = FakeDeliveryZoneRepository()
    zones.zone = None
    product = build_product()
    with pytest.raises(DeliveryUnavailableError):
        await execute_create_order(delivery_zone_repository=zones, product=product)
    assert product.stock_quantity == Decimal("10")
    assert product.reserved_quantity == Decimal("0")


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["wrong_weekday", "elapsed_today", "wrong_method", "pickup_only_slot", "disabled"])
async def test_create_order_rejects_unavailable_slot_before_reserving_stock(case) -> None:
    from source.config.settings import settings

    today = datetime.now(settings.tz).date()
    delivery_date = today + timedelta(days=1)
    slot = SimpleNamespace(
        id=22, is_active=True, delivery_type="delivery", pickup_point_id=None,
        weekdays="0,1,2,3,4,5,6", start_time=time(10), end_time=time(12), orders_limit=10,
    )
    config = None
    if case == "disabled":
        config = SimpleNamespace(has_time_slots=False)
    elif case == "wrong_weekday":
        slot.weekdays = str((delivery_date.weekday() + 1) % 7)
    elif case == "elapsed_today":
        delivery_date = today
        slot.start_time, slot.end_time = time(0), time(0, 1)
    elif case == "wrong_method":
        slot.delivery_type = "pickup"
    else:
        slot.pickup_point_id = 1
    product = build_product()
    stock_before = (product.stock_quantity, product.reserved_quantity)

    with pytest.raises(DeliveryTimeSlotUnavailableError):
        await execute_create_order(product=product, delivery_date=delivery_date, time_slot=slot, delivery_settings=config)

    assert (product.stock_quantity, product.reserved_quantity) == stock_before


def test_create_order_requires_date_when_slot_is_supplied() -> None:
    with pytest.raises(ValidationError, match="Укажите дату получения"):
        OrderCreateRequest(
            delivery_type="pickup", pickup_point_id=1, payment_method="online",
            customer_name="Покупатель", customer_phone="+79990000003", delivery_time_slot_id=1,
        )


def test_create_order_rejects_past_delivery_date() -> None:
    with pytest.raises(ValidationError, match="date не должна быть в прошлом"):
        OrderCreateRequest(
            delivery_type="pickup", pickup_point_id=1, payment_method="online",
            customer_name="Покупатель", customer_phone="+79990000003", delivery_date=date(2000, 1, 1),
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("label,expected", [("Утренний интервал", "Утренний интервал"), (None, "10:00–12:00")])
async def test_order_detail_preserves_selected_delivery_date_and_interval(label, expected) -> None:
    order = build_order_detail()
    order.delivery_date = date(2026, 5, 12)
    order.delivery_time_slot_id = 22
    slot = SimpleNamespace(id=22, label=label, start_time=time(10), end_time=time(12))

    response = await execute_get_order_detail(order=order, time_slot=slot)

    assert response.delivery_date == order.delivery_date
    assert response.delivery_time_slot_id == 22
    assert response.delivery_time_slot_label == expected


@pytest.mark.asyncio
async def test_order_rejects_zone_minimum_before_reserving_stock() -> None:
    from source.errors.delivery import DeliveryMinOrderAmountError

    product = build_product()
    stock_before = (product.stock_quantity, product.reserved_quantity)
    zone = SimpleNamespace(id=1, name="Центральная зона", city="Москва", price=Decimal("37.25"), min_order_amount=Decimal("1000"), free_delivery_from=None)

    with pytest.raises(DeliveryMinOrderAmountError) as error:
        await execute_create_order(product=product, delivery_zone_repository=FakeDeliveryZoneRepository(zone))

    assert error.value.min_amount == Decimal("1000")
    assert (product.stock_quantity, product.reserved_quantity) == stock_before


@pytest.mark.asyncio
async def test_order_uses_zone_free_delivery_threshold_in_its_saved_totals() -> None:
    zone = SimpleNamespace(id=1, name="Центральная зона", city="Москва", price=Decimal("37.25"), min_order_amount=Decimal("0"), free_delivery_from=Decimal("100"))

    result = await execute_create_order(delivery_zone_repository=FakeDeliveryZoneRepository(zone))

    assert result.response.delivery_price == Decimal("0")
    assert result.response.final_price == result.response.subtotal - result.response.discount_amount - result.response.promo_discount_amount


@pytest.mark.asyncio
@pytest.mark.parametrize("legacy_cache", [False, True])
async def test_customer_order_detail_keeps_complete_address_and_refreshes_legacy_cache(legacy_cache):
    address = SimpleNamespace(id=5, city="Москва", street="Тверская", house="10", apartment="15",
                              building="Б", entrance="3", floor="4", intercom="99", comment="Зелёная дверь")
    cache = FakeOrderCacheService()
    if legacy_cache:
        cached = await execute_get_order_detail(address=address)
        cache.values["orders:detail:1:101"] = cached.model_dump_json(exclude={"address": {"building", "entrance", "floor", "intercom"}})
    response = await execute_get_order_detail(address=address, order_cache_service=cache)
    assert response.address.model_dump() == vars(address)


@pytest.mark.asyncio
@pytest.mark.parametrize("method", ["pickup", "delivery"])
async def test_closed_branch_only_accepts_confirmed_preorder(method):
    from source.config.settings import settings
    from source.utils.schedule import get_default_schedule, preorder_label

    today = datetime.now(settings.tz).date()
    opening = datetime.combine(today + timedelta(days=1), time(8), tzinfo=settings.tz)
    week = get_default_schedule()
    week[today.weekday()]["is_day_off"] = True
    branch = SimpleNamespace(id=1, is_active=True, schedule=week)
    args = dict(delivery_type=method, pickup_point=branch)
    product = build_product()
    before = product.reserved_quantity
    for timestamp in (None, opening - timedelta(minutes=1), opening + timedelta(days=1)):
        with pytest.raises(StoreHoursChangedError):
            await execute_create_order(**args, preorder_at=timestamp, product=product)
    assert product.reserved_quantity == before

    result = await execute_create_order(**args, preorder_at=opening)
    order = result.order_repository.order
    assert order.delivery_date == opening.date()
    assert order.preorder_at == opening
    assert preorder_label(order) == "Предзаказ · обработка с 08:00"

    with pytest.raises(StoreHoursChangedError):
        await execute_create_order(**args, has_intervals=True, preorder_at=opening)
    slot = SimpleNamespace(
        id=3, is_active=True, delivery_type=method, pickup_point_id=None,
        weekdays="0,1,2,3,4,5,6", start_time=time(7), end_time=time(9), orders_limit=5, label=None,
    )
    with pytest.raises(DeliveryTimeSlotUnavailableError):
        await execute_create_order(**args, delivery_date=opening.date(), time_slot=slot)
    slot.start_time = time(8)
    result = await execute_create_order(**args, delivery_date=opening.date(), time_slot=slot)
    assert result.order_repository.order.delivery_time_slot_id == slot.id
    assert result.order_repository.order.preorder_at is None

    for day in week:
        day["is_day_off"] = True
    with pytest.raises(StoreHoursChangedError):
        await execute_create_order(**args, preorder_at=opening)
    branch.schedule = None
    branch.working_hours = "Круглосуточно"
    with pytest.raises(StoreHoursChangedError):
        await execute_create_order(**args, preorder_at=opening)
