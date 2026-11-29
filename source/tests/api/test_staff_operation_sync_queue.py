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
from source.db.models.order_status_history import OrderStatusHistory
from source.db.models.user import User
from source.tests.api.test_profile_address_concurrency import address_database


@pytest.mark.asyncio
@pytest.mark.parametrize("operation,initial,target,delivery_type", [
    ("start-assembly", "confirmed", "assembling", "delivery"),
    ("start-assembly", "confirmed", "assembling", "pickup"),
    ("complete-assembly", "assembling", "assembled", "delivery"),
    ("complete-assembly", "assembling", "assembled", "pickup"),
    ("take-delivery", "assembled", "delivering", "delivery"),
    ("mark-delivered", "delivering", "delivered", "delivery"),
])
async def test_staff_transition_requeues_synced_order_once(address_database, operation, initial, target, delivery_type):
    api = os.environ.get("GROCERY_AUDIT_API_URL")
    one_c_token = os.environ.get("GROCERY_AUDIT_ONE_C_TOKEN")
    if not api or not one_c_token:
        pytest.skip("Requires dedicated local API and test-only integration token")
    parsed = urlparse(api)
    assert parsed.scheme == "http" and parsed.hostname in {"127.0.0.1", "localhost"}
    assert parsed.port in {18009, 18019, 18020} and parsed.path in {"", "/"}

    async def request(path, authorization, body=None):
        def send():
            req = Request(api.rstrip("/") + path, method="POST" if body is not None else "GET",
                data=json.dumps(body).encode() if body is not None else None,
                headers={"Content-Type": "application/json", "Authorization": "Bearer " + authorization})
            try:
                with urlopen(req, timeout=15) as response:
                    return response.status, json.load(response)
            except HTTPError as error:
                return error.code, json.load(error)
        return await asyncio.to_thread(send)

    factory, owner_id = address_database
    try:
        async with factory() as session:
            owner = await session.get(User, owner_id)
            order = Order(user_id=owner_id, order_number="STAFF-SYNC-" + uuid4().hex,
                status=initial, sync_status="synced", external_1c_id="audit-synced-order",
                payment_status="paid", payment_method="on_delivery", delivery_type=delivery_type,
                customer_name=owner.name, customer_phone=owner.phone, subtotal=5000, final_price=5000, items_count=0)
            session.add(order)
            await session.commit()
        status, login = await request("/api/auth/login", "unused-test-token",
            {"login": "+79990000001", "password": "StrongPassword123"})
        assert status == 200
        token = login["access_token"]
        for _ in range(2):
            status, response = await request(f"/api/admin/orders/{order.id}/{operation}", token, {})
            assert status == 200
            assert response["status"] == target
        async with factory() as session:
            stored = await session.get(Order, order.id)
            assert stored.status == target
            assert stored.sync_status == "pending_status_update"
            history = await session.scalar(select(func.count()).select_from(OrderStatusHistory).where(OrderStatusHistory.order_id == order.id))
            assert history == 1
        status, queued = await request("/api/integration/1c/orders/pending?limit=200&status=pending_status_update", one_c_token)
        assert status == 200
        own = [item for item in queued["items"] if item["id"] == order.id]
        assert len(own) == 1
        assert own[0]["status"] == target
        assert float(own[0]["totals"]["final_price"]) == 5000
    finally:
        async with factory() as session:
            await session.execute(delete(Order).where(Order.user_id == owner_id))
            await session.commit()
