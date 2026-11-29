import asyncio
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
from source.db.models.order_status_history import OrderStatusHistory
from source.db.models.payment import Payment
from source.db.models.user import User
from source.services.auth import AuthService
from source.tests.api.test_profile_address_concurrency import address_database


@pytest.mark.asyncio
@pytest.mark.parametrize("placeholder", [False, True])
@pytest.mark.parametrize("parallel", [False, True])
async def test_create_already_settled_payment_is_atomic_and_notifies_once(address_database, placeholder, parallel):
    api = os.environ.get("GROCERY_AUDIT_IMMEDIATE_PAID_API_URL")
    if not api:
        pytest.skip("Requires isolated provider returning succeeded on creation")
    parsed = urlparse(api)
    assert parsed.scheme == "http" and parsed.hostname in {"127.0.0.1", "localhost"}
    assert parsed.port == 18023 and parsed.path in {"", "/"}

    async def call(path, body=None, token=None):
        def send():
            request = Request(api + path, data=json.dumps(body).encode() if body is not None else None,
                headers={"Content-Type": "application/json", **({"Authorization": "Bearer " + token} if token else {})})
            try:
                with urlopen(request, timeout=15) as response:
                    return response.status, json.load(response)
            except HTTPError as error:
                return error.code, json.load(error)
        return await asyncio.to_thread(send)

    factory, owner_id = address_database
    try:
        async with factory() as session:
            owner = await session.get(User, owner_id)
            password = "Immediate" + uuid4().hex + "aA1"
            owner.password_hash = AuthService().hash_password(password)
            order = Order(user_id=owner_id, order_number="IMMEDIATE-" + uuid4().hex,
                status="pending_payment", payment_status="unpaid", sync_status="synced",
                payment_method="online", delivery_type="pickup", customer_name=owner.name,
                customer_phone=owner.phone, subtotal=5000, final_price=5000, items_count=0)
            session.add(order)
            await session.flush()
            if placeholder:
                session.add(Payment(order_id=order.id, amount=5000, status="unpaid", provider="yookassa"))
            await session.commit()
        status, auth = await call("/api/auth/login", {"login": owner.phone, "password": password})
        assert status == 200
        token = auth["access_token"]
        for path in [f"/api/orders/{order.id}", f"/api/orders/{order.id}/status", "/api/notifications", "/api/notifications?unread_only=true"]:
            assert (await call(path, token=token))[0] == 200
        results = await asyncio.gather(*[
            call("/api/payments/create", {"order_id": order.id}, token) for _ in range(2 if parallel else 1)
        ])
        assert sorted(code for code, _ in results) == ([201, 400] if parallel else [201])
        created = next(body for code, body in results if code == 201)
        assert created["status"] == "paid"
        async with factory() as session:
            stored = await session.get(Order, order.id)
            payment = await session.scalar(select(Payment).where(Payment.order_id == order.id))
            assert payment.paid_at.isoformat() == "2026-11-29T07:00:00+00:00"
            assert (stored.status, stored.payment_status, stored.sync_status) == ("new", "paid", "pending")
            assert await session.scalar(select(func.count()).select_from(Payment).where(Payment.order_id == order.id)) == 1
            assert await session.scalar(select(func.count()).select_from(OrderStatusHistory).where(OrderStatusHistory.order_id == order.id)) == 1
            assert await session.scalar(select(func.count()).select_from(Notification).where(Notification.user_id == owner_id, Notification.type == "payment")) == 1
        for path in [f"/api/orders/{order.id}", f"/api/orders/{order.id}/status"]:
            status, body = await call(path, token=token)
            assert status == 200 and body["status"] == "new" and body["payment_status"] == "paid"
        assert (await call(f"/api/payments/{created['id']}", token=token))[1]["status"] == "paid"
        for suffix in ["", "?unread_only=true"]:
            status, body = await call("/api/notifications" + suffix, token=token)
            assert status == 200 and body["total"] == 1 and body["unread_count"] == 1
    finally:
        async with factory() as session:
            await session.execute(delete(Order).where(Order.user_id == owner_id))
            await session.commit()
