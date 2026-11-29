import asyncio
import json
import os
from urllib.error import HTTPError
from urllib.parse import urlparse
from urllib.request import Request, urlopen
from uuid import uuid4

import pytest
from sqlalchemy import delete

from source.db.models.order import Order
from source.db.models.user import User
from source.services.auth import AuthService
from source.tests.api.test_profile_address_concurrency import address_database


@pytest.mark.asyncio
async def test_processing_filter_includes_orders_awaiting_confirmation(address_database):
    api = os.environ.get("GROCERY_AUDIT_API_URL")
    if not api:
        pytest.skip("Requires dedicated local API")
    parsed = urlparse(api)
    assert parsed.scheme == "http" and parsed.hostname in {"127.0.0.1", "localhost"}
    assert parsed.port in {18009, 18019, 18020} and parsed.path in {"", "/"}

    async def request(path, token=None, body=None):
        def send():
            req = Request(api.rstrip("/") + path, method="POST" if body else "GET",
                data=json.dumps(body).encode() if body else None,
                headers={"Content-Type": "application/json", **({"Authorization": "Bearer " + token} if token else {})})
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
            password = "AwaitingConfirmation" + uuid4().hex + "aA1"
            owner.password_hash = AuthService().hash_password(password)
            orders = []
            for status in ["awaiting_confirmation", "confirmed", "new"]:
                order = Order(user_id=owner_id, order_number="PROFILE-FILTER-" + uuid4().hex,
                    status=status, payment_status="unpaid", payment_method="on_delivery", delivery_type="pickup",
                    customer_name=owner.name, customer_phone=owner.phone, subtotal=5000, final_price=5000, items_count=0)
                session.add(order)
                orders.append(order)
            await session.commit()
        status, login = await request("/api/auth/login", body={"login": owner.phone, "password": password})
        assert status == 200
        token = login["access_token"]
        status, all_orders = await request("/api/profile/orders", token)
        assert status == 200
        assert all_orders["total"] == 3
        assert all_orders["status_counts"] == {"awaiting_confirmation": 1, "confirmed": 1, "new": 1}
        status, processing = await request("/api/profile/orders?status_group=processing", token)
        assert status == 200
        assert processing["total"] == 2
        assert {order["id"] for order in processing["items"]} == {orders[0].id, orders[1].id}
        assert all(float(order["final_price"]) == 5000 for order in processing["items"])
        status, new = await request("/api/profile/orders?status_group=new", token)
        assert status == 200
        assert [order["id"] for order in new["items"]] == [orders[2].id]
    finally:
        async with factory() as session:
            await session.execute(delete(Order).where(Order.user_id == owner_id))
            await session.commit()
