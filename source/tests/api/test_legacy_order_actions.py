from uuid import uuid4

import pytest
from sqlalchemy import delete, select

from source.db.models.order import Order
from source.db.models.order_item import OrderItem
from source.db.models.order_status_history import OrderStatusHistory
from source.db.models.user import User
from source.db.models.product import Product
from source.services.auth import AuthService
from source.tests.api.test_profile_address_concurrency import address_database
from source.tests.api.test_staff_operation_boundaries import staff_api
from source.tests.api.test_telegram_notification_channels import call


@pytest.mark.asyncio
@pytest.mark.parametrize("initial,endpoint,method,payload,expected", [
    ("created", "/confirm", "POST", {"notify_customer": False}, "confirmed"),
    ("created", "/status", "PATCH", {"status": "confirmed", "notify_customer": False}, "confirmed"),
    ("paid", "/status", "PATCH", {"status": "assembling", "notify_customer": False}, "assembling"),
    ("in_delivery", "/status", "PATCH", {"status": "completed", "notify_customer": False}, "completed"),
    ("created", "", "PATCH", {"comment": "Legacy order comment"}, "created"),
    ("paid", "", "PATCH", {"comment": "Legacy order comment"}, "paid"),
])
async def test_existing_legacy_orders_remain_actionable_without_rewriting_history(address_database, staff_api, initial, endpoint, method, payload, expected):
    factory, owner_id = address_database
    api, admin = staff_api
    order_id = None
    product_id = None
    try:
        async with factory() as session:
            owner = await session.get(User, owner_id)
            order = Order(user_id=owner_id, order_number="AUDIT-LEGACY-" + uuid4().hex, status=initial,
                payment_method="on_delivery", payment_status="paid", delivery_type="delivery",
                customer_name=owner.name, customer_phone=owner.phone, subtotal=5000, final_price=5000, items_count=0)
            session.add(order)
            await session.flush()
            order_id = order.id
            if endpoint == "/confirm":
                product = Product(name="Legacy order product", slug="audit-legacy-product-" + uuid4().hex, price=5000, unit="шт", stock_quantity=9, reserved_quantity=1)
                session.add(product)
                await session.flush()
                product_id = product.id
                session.add(OrderItem(order_id=order_id, product_id=product.id, product_name=product.name, product_slug=product.slug,
                    quantity=1, unit="шт", product_type="piece", price=5000, total_price=5000, final_price=5000))
                order.items_count = 1
            await session.commit()
            customer_token = AuthService().create_access_token(user_id=owner_id, role=owner.role)
        status, previous_list = await call(api, "/api/profile/orders", "GET", token=customer_token)
        assert status == 200 and previous_list["items"][0]["status"] == initial
        status, previous_admin_list = await call(api, f"/api/admin/users/{owner_id}/orders", token=admin)
        assert status == 200 and previous_admin_list["items"][0]["status"] == initial
        status, response = await call(api, f"/api/admin/orders/{order_id}" + endpoint, method, payload, admin)
        assert status == 200, response
        status, current_list = await call(api, "/api/profile/orders", "GET", token=customer_token)
        assert status == 200 and current_list["items"][0]["status"] == expected
        status, current_admin_list = await call(api, f"/api/admin/users/{owner_id}/orders", token=admin)
        assert status == 200 and current_admin_list["items"][0]["status"] == expected
        async with factory() as session:
            stored = await session.get(Order, order_id)
            assert stored.status == expected
            if endpoint:
                events = (await session.scalars(select(OrderStatusHistory).where(OrderStatusHistory.order_id == order_id))).all()
                assert len(events) == 1 and events[0].old_status == initial and events[0].status == expected
            else:
                assert stored.comment == payload["comment"]
    finally:
        if order_id:
            async with factory() as session:
                await session.execute(delete(Order).where(Order.id == order_id))
                if product_id:
                    await session.execute(delete(Product).where(Product.id == product_id))
                await session.commit()


@pytest.mark.asyncio
async def test_customer_can_cancel_legacy_created_order_like_a_new_order(address_database, staff_api):
    factory, owner_id = address_database
    api, _ = staff_api
    order_id = None
    try:
        async with factory() as session:
            owner = await session.get(User, owner_id)
            order = Order(user_id=owner_id, order_number="AUDIT-LEGACY-CANCEL-" + uuid4().hex[:24], status="created",
                payment_method="on_delivery", payment_status="unpaid", delivery_type="pickup",
                customer_name=owner.name, customer_phone=owner.phone, subtotal=5000, final_price=5000, items_count=0)
            session.add(order)
            await session.commit()
            order_id = order.id
            token = AuthService().create_access_token(user_id=owner_id, role=owner.role)
        status, response = await call(api, f"/api/orders/{order_id}/cancel", "POST", {"reason": "Changed plans"}, token)
        assert status == 200, response
        async with factory() as session:
            assert (await session.get(Order, order_id)).status == "cancelled"
    finally:
        if order_id:
            async with factory() as session:
                await session.execute(delete(Order).where(Order.id == order_id))
                await session.commit()
