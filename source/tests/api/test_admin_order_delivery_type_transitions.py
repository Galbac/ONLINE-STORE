import asyncio
from uuid import uuid4

import pytest
from sqlalchemy import delete, func, select

from source.db.models.order import Order
from source.db.models.order_item import OrderItem
from source.db.models.order_status_history import OrderStatusHistory
from source.db.models.notification import Notification
from source.db.models.product import Product
from source.db.models.product_stock import ProductStock
from source.db.models.pickup_point import PickupPoint
from source.db.models.user import User
from source.tests.api.test_profile_address_concurrency import address_database
from source.tests.api.test_staff_operation_boundaries import send, staff_api


@pytest.mark.asyncio
@pytest.mark.parametrize("delivery_type,initial,target,expected", [
    ("pickup", "assembling", "delivering", 400),
    ("pickup", "assembled", "delivering", 400),
    ("pickup", "delivering", "delivered", 400),
    ("delivery", "assembled", "ready_for_pickup", 400),
    ("pickup", "assembled", "ready_for_pickup", 200),
    ("delivery", "assembled", "delivering", 200),
    ("delivery", "delivering", "delivered", 200),
])
async def test_admin_status_transition_respects_order_receiving_method(address_database, staff_api, delivery_type, initial, target, expected):
    factory, owner_id = address_database
    api, admin = staff_api
    product_id = None
    try:
        async with factory() as session:
            owner = await session.get(User, owner_id)
            point = await session.scalar(select(PickupPoint.id).where(PickupPoint.is_active.is_(True)).order_by(PickupPoint.id).limit(1))
            assert point is not None
            product = Product(name="Receiving method fixture", slug="receiving-method-" + uuid4().hex,
                price=5000, unit="шт", stock_quantity=9, reserved_quantity=1)
            session.add(product)
            await session.flush()
            product_id = product.id
            session.add(ProductStock(product_id=product.id, pickup_point_id=point, stock_quantity=9, reserved_quantity=1, price=5000))
            order = Order(user_id=owner_id, order_number="RECEIVING-METHOD-" + uuid4().hex[:20], status=initial,
                sync_status="synced", payment_method="on_delivery", payment_status="unpaid", delivery_type=delivery_type,
                pickup_point_id=point if delivery_type == "pickup" else None, customer_name=owner.name,
                customer_phone=owner.phone, subtotal=5000, final_price=5000, items_count=1)
            session.add(order)
            await session.flush()
            session.add(OrderItem(order_id=order.id, product_id=product.id, product_name=product.name,
                product_slug=product.slug, quantity=1, unit="шт", product_type="piece", price=5000, total_price=5000, final_price=5000))
            await session.commit()
            before = order.updated_date
        status, response = await asyncio.to_thread(send, api, f"/api/admin/orders/{order.id}/status", admin,
            {"status": target, "notify_customer": True}, "PATCH")
        assert status == expected
        async with factory() as session:
            stored = await session.get(Order, order.id)
            if expected == 400:
                assert isinstance(response["detail"], str)
                assert (stored.status, stored.payment_status, stored.sync_status, stored.updated_date) == (initial, "unpaid", "synced", before)
                assert await session.scalar(select(func.count()).select_from(OrderStatusHistory).where(OrderStatusHistory.order_id == order.id)) == 0
                assert await session.scalar(select(func.count()).select_from(Notification).where(Notification.user_id == owner_id)) == 0
                assert (await session.get(Product, product.id)).reserved_quantity == 1
            else:
                assert stored.status == target
                assert stored.sync_status == "pending_status_update"
                assert stored.payment_status == ("paid" if target == "delivered" else "unpaid")
    finally:
        async with factory() as session:
            await session.execute(delete(Order).where(Order.user_id == owner_id))
            if product_id is not None:
                await session.execute(delete(Product).where(Product.id == product_id))
            await session.commit()
