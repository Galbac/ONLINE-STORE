import asyncio
import json
import os
from urllib.error import HTTPError
from urllib.parse import urlparse
from urllib.request import Request, urlopen
from uuid import uuid4

import pytest
from sqlalchemy import delete, func, select

from source.db.models.order import Order
from source.db.models.order_item import OrderItem
from source.db.models.product import Product
from source.db.models.notification import Notification
from source.db.models.user import User
from source.tests.api.test_profile_address_concurrency import address_database
from source.tests.api.test_staff_operation_boundaries import staff_api


async def call(base, path, method="GET", body=None, token=None):
    def request():
        req = Request(base.rstrip("/") + path, method=method,
            data=json.dumps(body).encode() if body is not None else None,
            headers={"Content-Type": "application/json", **({"Authorization": "Bearer " + token} if token else {})})
        try:
            with urlopen(req, timeout=15) as response:
                return response.status, json.load(response)
        except HTTPError as error:
            return error.code, json.load(error)
    return await asyncio.to_thread(request)


@pytest.mark.asyncio
@pytest.mark.parametrize("operation,initial", [("take-delivery", "assembled"), ("mark-delivered", "delivering")])
async def test_customer_telegram_channel_toggle_does_not_suppress_in_app_notices(address_database, staff_api, operation, initial):
    factory, owner_id = address_database
    api, admin = staff_api
    provider = os.environ.get("GROCERY_AUDIT_PROVIDER_URL")
    if not provider:
        pytest.skip("Requires dedicated local Telegram provider emulator")
    parsed = urlparse(provider)
    assert parsed.hostname in {"localhost", "127.0.0.1"} and parsed.scheme == "http" and parsed.port == 19120
    assert urlparse(api).port == 18019
    status, original = await call(api, "/api/admin/notifications/settings", token=admin)
    assert status == 200
    chat = "audit-customer-" + uuid4().hex
    product_id = None
    try:
        async with factory() as session:
            owner = await session.get(User, owner_id)
            owner.telegram_chat_id = chat
            product = Product(name="Telegram channel fixture", slug="telegram-channel-" + uuid4().hex,
                price=5000, unit="шт", stock_quantity=10, reserved_quantity=2)
            session.add(product)
            await session.flush()
            product_id = product.id
            await session.commit()
        observed = []
        for enabled in [False, True]:
            status, changed = await call(api, "/api/admin/notifications/settings", "PATCH",
                {"telegram_enabled": enabled, "notify_customer_delivery": True}, admin)
            assert status == 200 and changed["telegram_enabled"] is enabled
            async with factory() as session:
                order = Order(user_id=owner_id, order_number="TG-CHANNEL-" + uuid4().hex[:20],
                    status=initial, payment_method="on_delivery", payment_status="unpaid", delivery_type="delivery",
                    customer_name=owner.name, customer_phone=owner.phone, subtotal=5000, final_price=5000, items_count=1)
                session.add(order)
                await session.flush()
                session.add(OrderItem(order_id=order.id, product_id=product.id, product_name=product.name,
                    product_slug=product.slug, quantity=1, unit="шт", product_type="piece", price=5000, total_price=5000, final_price=5000))
                await session.commit()
            status, _ = await call(api, f"/api/admin/orders/{order.id}/{operation}", "POST", {}, admin)
            assert status == 200
            status, events = await call(provider, "/events")
            assert status == 200
            sent = [event for event in events if event.get("path", "").startswith("/telegram/") and event.get("body", {}).get("chat_id") == chat]
            async with factory() as session:
                assert await session.scalar(select(func.count()).select_from(Notification).where(Notification.user_id == owner_id)) == (2 if enabled else 1)
            observed.append((enabled, len(sent)))
        assert observed == [(False, 0), (True, 1)]
    finally:
        status, _ = await call(api, "/api/admin/notifications/settings", "PATCH",
            {"telegram_enabled": original["telegram_enabled"], "notify_customer_delivery": original["notify_customer_delivery"]}, admin)
        assert status == 200
        async with factory() as session:
            await session.execute(delete(Order).where(Order.user_id == owner_id))
            if product_id is not None:
                await session.execute(delete(Product).where(Product.id == product_id))
            await session.commit()


@pytest.mark.asyncio
@pytest.mark.parametrize("admin_enabled,channel_enabled,provider_failed", [(False, True, False), (True, False, False), (True, True, False), (True, True, True)])
async def test_admin_new_order_telegram_uses_saved_chat_and_independent_event_toggle(address_database, staff_api, admin_enabled, channel_enabled, provider_failed):
    from source.db.models.pickup_point import PickupPoint
    from source.db.models.product_stock import ProductStock
    from source.services.auth import AuthService

    factory, owner_id = address_database
    api, admin = staff_api
    provider = os.environ.get("GROCERY_AUDIT_PROVIDER_URL")
    if not provider:
        pytest.skip("Requires dedicated local Telegram provider emulator")
    parsed = urlparse(provider)
    assert parsed.hostname in {"localhost", "127.0.0.1"} and parsed.scheme == "http" and parsed.port == 19120
    assert urlparse(api).port == 18019
    status, original = await call(api, "/api/admin/notifications/settings", token=admin)
    assert status == 200
    fields = ["telegram_enabled", "telegram_admin_chat_id", "notify_admin_new_order", "notify_customer_order_created"]
    chat = "-100" + str(uuid4().int % 10**12).zfill(12)
    product_id = None
    try:
        status, _ = await call(api, "/api/admin/notifications/settings", "PATCH", {
            "telegram_enabled": channel_enabled, "telegram_admin_chat_id": chat,
            "notify_admin_new_order": admin_enabled, "notify_customer_order_created": provider_failed,
        }, admin)
        assert status == 200
        assert (await call(provider, "/control", "POST", {"telegram_failure": provider_failed}))[0] == 200
        async with factory() as session:
            owner = await session.get(User, owner_id)
            password = "TelegramOrder" + uuid4().hex + "aA1"
            owner.password_hash = AuthService().hash_password(password)
            owner.is_phone_verified = True
            point = await session.scalar(select(PickupPoint.id).where(PickupPoint.is_active.is_(True)).order_by(PickupPoint.id).limit(1))
            assert point is not None
            product = Product(name="Telegram admin order fixture", slug="telegram-order-" + uuid4().hex, price=5000, unit="шт", stock_quantity=10)
            session.add(product)
            await session.flush()
            product_id = product.id
            session.add(ProductStock(product_id=product.id, pickup_point_id=point, stock_quantity=10, price=5000))
            await session.commit()
        status, auth = await call(api, "/api/auth/login", "POST", {"login": owner.phone, "password": password})
        assert status == 200
        customer = auth["access_token"]
        assert (await call(api, f"/api/cart/items?store_id={point}", "POST", {"product_id": product.id, "quantity": 1}, customer))[0] == 201
        status, order = await call(api, f"/api/orders?store_id={point}", "POST", {
            "delivery_type": "pickup", "pickup_point_id": point, "payment_method": "on_delivery",
            "customer_name": owner.name, "customer_phone": owner.phone,
        }, customer)
        assert status == 201
        status, events = await call(provider, "/events")
        assert status == 200
        sent = [event for event in events if event.get("path", "").startswith("/telegram/") and event.get("body", {}).get("chat_id") == chat]
        assert len(sent) == int(admin_enabled and channel_enabled)
        if sent:
            assert order["order_number"] in sent[0]["body"]["text"]
        async with factory() as session:
            assert await session.scalar(select(func.count()).select_from(Notification).where(Notification.user_id == owner_id)) == int(provider_failed)
    finally:
        assert (await call(provider, "/control", "POST", {"telegram_failure": False}))[0] == 200
        assert (await call(api, "/api/admin/notifications/settings", "PATCH", {field: original[field] for field in fields}, admin))[0] == 200
        async with factory() as session:
            await session.execute(delete(Order).where(Order.user_id == owner_id))
            if product_id is not None:
                await session.execute(delete(Product).where(Product.id == product_id))
            await session.commit()
