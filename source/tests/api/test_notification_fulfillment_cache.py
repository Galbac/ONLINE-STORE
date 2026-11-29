import asyncio
import json
from urllib.request import Request, urlopen
from uuid import uuid4

import pytest
from sqlalchemy import delete, func, select

from source.db.models.order import Order
from source.db.models.order_item import OrderItem
from source.db.models.product import Product
from source.db.models.notification import Notification
from source.db.models.user import User
from source.services.auth import AuthService
from source.tests.api.test_profile_address_concurrency import address_database
from source.tests.api.test_staff_operation_boundaries import send, staff_api


@pytest.mark.asyncio
async def test_new_fulfillment_notices_replace_warmed_empty_and_unread_lists(address_database, staff_api):
    factory, owner_id = address_database
    api, admin = staff_api

    async def get(path, token):
        def request():
            with urlopen(Request(api + path, headers={"Authorization": "Bearer " + token}), timeout=15) as response:
                assert response.status == 200
                return json.load(response)
        return await asyncio.to_thread(request)

    product_id = None
    try:
        async with factory() as session:
            owner = await session.get(User, owner_id)
            password = "NotificationCache" + uuid4().hex + "aA1"
            owner.password_hash = AuthService().hash_password(password)
            product = Product(name="Notification cache fixture", slug="notification-cache-" + uuid4().hex,
                price=5000, unit="шт", stock_quantity=9)
            session.add(product)
            await session.flush()
            product_id = product.id
            order = Order(user_id=owner_id, order_number="NOTIFICATION-CACHE-" + uuid4().hex[:20],
                status="new", sync_status="pending", payment_method="on_delivery", payment_status="unpaid",
                delivery_type="delivery", customer_name=owner.name, customer_phone=owner.phone,
                subtotal=5000, final_price=5000, items_count=1)
            session.add(order)
            await session.flush()
            session.add(OrderItem(order_id=order.id, product_id=product.id, product_name=product.name,
                product_slug=product.slug, quantity=1, unit="шт", product_type="piece", price=5000,
                total_price=5000, final_price=5000))
            await session.commit()
        status, login = await asyncio.to_thread(send, api, "/api/auth/login", "unused-test-token",
            {"login": owner.phone, "password": password})
        assert status == 200
        token = login["access_token"]
        for query in ["", "?unread_only=true"]:
            assert (await get("/api/notifications" + query, token))["items"] == []
        for expected, operation in enumerate(["confirm", "start-assembly", "complete-assembly", "take-delivery", "mark-delivered"], start=1):
            body = {"notify_customer": True} if operation == "confirm" else {}
            status, _ = await asyncio.to_thread(send, api, f"/api/admin/orders/{order.id}/{operation}", admin, body)
            assert status == 200
            async with factory() as session:
                assert await session.scalar(select(func.count()).select_from(Notification).where(Notification.user_id == owner_id)) == expected
            assert (await get("/api/notifications/unread-count", token))["unread_count"] == expected
            for query in ["", "?unread_only=true"]:
                notifications = await get("/api/notifications" + query, token)
                assert notifications["total"] == expected
                assert notifications["unread_count"] == expected
                assert len(notifications["items"]) == expected
                assert all(item["is_read"] is False for item in notifications["items"])
        notice = notifications["items"][0]
        status, read = await asyncio.to_thread(send, api, f"/api/notifications/{notice['id']}/read", token, {}, "PATCH")
        assert status == 200 and read["is_read"] is True and read["read_at"] is not None
        assert (await get("/api/notifications", token))["total"] == 5
        assert (await get("/api/notifications?unread_only=true", token))["total"] == 4
        assert (await get("/api/notifications/unread-count", token))["unread_count"] == 4
    finally:
        async with factory() as session:
            await session.execute(delete(Order).where(Order.user_id == owner_id))
            if product_id is not None:
                await session.execute(delete(Product).where(Product.id == product_id))
            await session.commit()
