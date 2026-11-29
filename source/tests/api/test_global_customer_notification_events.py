import asyncio
import base64
import json
import os
from urllib.error import HTTPError
from urllib.parse import urlparse
from urllib.request import Request, urlopen
from uuid import uuid4

import pytest
from sqlalchemy import delete, func, select

from source.db.models.notification import Notification
from source.db.models.order import Order
from source.db.models.order_item import OrderItem
from source.db.models.payment import Payment
from source.db.models.pickup_point import PickupPoint
from source.db.models.product import Product
from source.db.models.product_stock import ProductStock
from source.db.models.user import User
from source.services.auth import AuthService
from source.tests.api.test_profile_address_concurrency import address_database
from source.tests.api.test_staff_operation_boundaries import staff_api


CASES = [
    ("order_created", "checkout", "new"),
    ("order_status", "confirm", "new"),
    ("order_status", "start-assembly", "confirmed"),
    ("order_status", "complete-assembly", "assembling"),
    ("delivery", "take-delivery", "assembled"),
    ("delivery", "mark-delivered", "delivering"),
    ("payment", "capture", "pending_payment"),
    ("payment", "detail", "pending_payment"),
]


@pytest.mark.asyncio
@pytest.mark.parametrize("event,operation,initial", CASES)
async def test_global_customer_event_toggle_controls_real_order_events(address_database, staff_api, event, operation, initial):
    factory, owner_id = address_database
    api, admin = staff_api
    provider = os.environ.get("GROCERY_AUDIT_PROVIDER_URL")
    if not provider:
        pytest.skip("Requires dedicated local payment provider emulator")
    parsed = urlparse(provider)
    assert parsed.scheme == "http" and parsed.hostname in {"127.0.0.1", "localhost"} and parsed.port == 19120
    assert urlparse(api).port == 18019

    async def call(base, path, method="GET", body=None, token=None, provider_request=False):
        def send():
            request = Request(base.rstrip("/") + path, method=method,
                data=json.dumps(body).encode() if body is not None else None,
                headers={"Content-Type": "application/json",
                    **({"Authorization": "Bearer " + token} if token else {}),
                    **({"Authorization": "Basic " + base64.b64encode(b"audit-shop:audit-secret").decode(),
                        "Idempotence-Key": uuid4().hex} if provider_request else {})})
            try:
                with urlopen(request, timeout=15) as response:
                    return response.status, json.load(response)
            except HTTPError as error:
                return error.code, json.load(error)
        return await asyncio.to_thread(send)

    status, original = await call(api, "/api/admin/notifications/settings", token=admin)
    assert status == 200
    field = "notify_customer_" + event
    product_id = None
    try:
        async with factory() as session:
            owner = await session.get(User, owner_id)
            password = "GlobalNotice" + uuid4().hex + "aA1"
            owner.password_hash = AuthService().hash_password(password)
            owner.is_phone_verified = True
            point_id = await session.scalar(select(PickupPoint.id).where(PickupPoint.is_active.is_(True)).order_by(PickupPoint.id).limit(1))
            assert point_id is not None
            product = Product(name="Global notification event fixture", slug="global-notice-" + uuid4().hex,
                price=5000, unit="шт", stock_quantity=10, reserved_quantity=2)
            session.add(product)
            await session.flush()
            product_id = product.id
            session.add(ProductStock(product_id=product.id, pickup_point_id=point_id, stock_quantity=10, price=5000))
            await session.commit()
        status, auth = await call(api, "/api/auth/login", "POST", {"login": owner.phone, "password": password})
        assert status == 200
        customer = auth["access_token"]
        observed = []
        for enabled in [False, True]:
            status, changed = await call(api, "/api/admin/notifications/settings", "PATCH", {field: enabled}, admin)
            assert status == 200 and changed[field] is enabled
            for query in ["", "?unread_only=true"]:
                assert (await call(api, "/api/notifications" + query, token=customer))[0] == 200
            if operation == "checkout":
                status, _ = await call(api, f"/api/cart/items?store_id={point_id}", "POST", {"product_id": product_id, "quantity": 1}, customer)
                assert status == 201
                status, response = await call(api, f"/api/orders?store_id={point_id}", "POST", {
                    "delivery_type": "pickup", "pickup_point_id": point_id, "payment_method": "on_delivery",
                    "customer_name": owner.name, "customer_phone": owner.phone,
                }, customer)
                assert status == 201
                order_id = response["id"]
            else:
                async with factory() as session:
                    order = Order(user_id=owner_id, order_number="GLOBAL-NOTICE-" + uuid4().hex[:20],
                        status=initial, sync_status="pending", payment_method="online" if event == "payment" else "on_delivery",
                        payment_status="waiting_for_capture" if event == "payment" else "unpaid", delivery_type="delivery",
                        customer_name=owner.name, customer_phone=owner.phone, subtotal=5000, final_price=5000, items_count=1)
                    session.add(order)
                    await session.flush()
                    order_id = order.id
                    session.add(OrderItem(order_id=order.id, product_id=product.id, product_name=product.name,
                        product_slug=product.slug, quantity=1, unit="шт", product_type="piece", price=5000,
                        total_price=5000, final_price=5000))
                    if event == "payment":
                        status, remote = await call(provider, "/yookassa/payments", "POST",
                            {"amount": {"value": "5000.00", "currency": "RUB"}, "metadata": {"order_id": order.id}}, provider_request=True)
                        assert status == 200
                        payment = Payment(order_id=order.id, amount=5000, status="waiting_for_capture", provider="yookassa",
                            provider_payment_id=remote["id"], payment_url=remote["confirmation"]["confirmation_url"])
                        session.add(payment)
                    await session.commit()
                if event == "payment":
                    if operation == "detail":
                        assert (await call(provider, f"/yookassa/payments/{remote['id']}/capture", "POST", {}, provider_request=True))[0] == 200
                        status, _ = await call(api, f"/api/payments/{payment.id}", token=customer)
                    else:
                        status, _ = await call(api, f"/api/payments/{payment.id}/confirm", "POST", {}, customer)
                else:
                    status, _ = await call(api, f"/api/admin/orders/{order.id}/{operation}", "POST", {"notify_customer": True}, admin)
                assert status == 200
            async with factory() as session:
                stored = await session.get(Order, order_id)
                assert stored.status == {"checkout": "new", "confirm": "confirmed", "start-assembly": "assembling",
                    "complete-assembly": "assembled", "take-delivery": "delivering", "mark-delivered": "delivered",
                    "capture": "new", "detail": "new"}[operation]
                if event == "payment":
                    assert stored.payment_status == "paid"
                count = await session.scalar(select(func.count()).select_from(Notification).where(Notification.user_id == owner_id))
            status, notices = await call(api, "/api/notifications", token=customer)
            assert status == 200 and notices["total"] == count
            observed.append((enabled, count))
        assert observed == [(False, 0), (True, 1)]
    finally:
        status, restored = await call(api, "/api/admin/notifications/settings", "PATCH", {field: original[field]}, admin)
        assert status == 200 and restored[field] is original[field]
        async with factory() as session:
            await session.execute(delete(Order).where(Order.user_id == owner_id))
            if product_id is not None:
                await session.execute(delete(Product).where(Product.id == product_id))
            await session.commit()
