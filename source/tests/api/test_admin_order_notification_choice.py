import asyncio
from uuid import uuid4

import pytest
from sqlalchemy import delete, func, select

from source.db.models.order import Order
from source.db.models.order_item import OrderItem
from source.db.models.product import Product
from source.db.models.notification import Notification
from source.db.models.user import User
from source.tests.api.test_profile_address_concurrency import address_database
from source.tests.api.test_staff_operation_boundaries import send, staff_api


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["confirm", "status", "cancel"])
@pytest.mark.parametrize("notify", [None, False, True])
async def test_admin_order_action_respects_customer_notification_choice(address_database, staff_api, operation, notify):
    factory, owner_id = address_database
    api, admin = staff_api
    product_id = None
    try:
        async with factory() as session:
            owner = await session.get(User, owner_id)
            product = Product(name="Notification choice fixture", slug="notification-choice-" + uuid4().hex,
                price=5000, unit="шт", stock_quantity=9, reserved_quantity=1)
            session.add(product)
            await session.flush()
            product_id = product.id
            order = Order(user_id=owner_id, order_number="NOTICE-CHOICE-" + uuid4().hex[:20],
                status="new", sync_status="pending", payment_method="on_delivery", payment_status="unpaid",
                delivery_type="delivery", customer_name=owner.name, customer_phone=owner.phone,
                subtotal=5000, final_price=5000, items_count=1)
            session.add(order)
            await session.flush()
            session.add(OrderItem(order_id=order.id, product_id=product.id, product_name=product.name,
                product_slug=product.slug, quantity=1, unit="шт", product_type="piece", price=5000,
                total_price=5000, final_price=5000))
            await session.commit()
        body = {"status": "awaiting_confirmation"} if operation == "status" else {}
        if notify is not None:
            body["notify_customer"] = notify
        status, _ = await asyncio.to_thread(send, api, f"/api/admin/orders/{order.id}/{operation}", admin,
            body, "PATCH" if operation == "status" else "POST")
        assert status == 200
        async with factory() as session:
            stored = await session.get(Order, order.id)
            assert stored.status == {"confirm": "confirmed", "status": "awaiting_confirmation", "cancel": "cancelled"}[operation]
            assert await session.scalar(select(func.count()).select_from(Notification).where(Notification.user_id == owner_id)) == int(notify is True)
    finally:
        async with factory() as session:
            await session.execute(delete(Order).where(Order.user_id == owner_id))
            if product_id is not None:
                await session.execute(delete(Product).where(Product.id == product_id))
            await session.commit()
