import asyncio
import json
import os
from datetime import timedelta
from urllib.error import HTTPError
from urllib.parse import urlparse
from urllib.request import Request, urlopen
from uuid import uuid4

import pytest
from sqlalchemy import delete, func, select

from source.db.models.order import Order
from source.db.models.user import User
from source.tests.api.test_profile_address_concurrency import address_database


@pytest.mark.asyncio
async def test_status_updates_reach_default_and_filtered_one_c_queue(address_database):
    api = os.environ.get("GROCERY_AUDIT_API_URL")
    token = os.environ.get("GROCERY_AUDIT_ONE_C_TOKEN")
    if not api or not token:
        pytest.skip("Requires dedicated local API and test-only integration token")
    parsed = urlparse(api)
    assert parsed.scheme == "http" and parsed.hostname in {"127.0.0.1", "localhost"}
    assert parsed.port in {18009, 18019, 18020} and parsed.path in {"", "/"}

    async def request(query, authorization=token):
        def send():
            req = Request(api.rstrip("/") + "/api/integration/1c/orders/pending?limit=200" + query,
                headers={"Authorization": "Bearer " + authorization})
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
            earliest = await session.scalar(select(func.min(Order.created_date)))
            order = Order(user_id=owner_id, order_number="ONE-C-STATUS-" + uuid4().hex,
                status="completed", payment_status="paid", sync_status="pending_status_update",
                payment_method="online", delivery_type="pickup", customer_name=owner.name,
                customer_phone=owner.phone, subtotal=5000, final_price=5000, items_count=0)
            if earliest is not None:
                order.created_date = earliest - timedelta(seconds=1)
            session.add(order)
            await session.commit()
        for query in ["", "&status=pending_status_update"]:
            status, body = await request(query)
            assert status == 200
            own = [item for item in body["items"] if item["id"] == order.id]
            assert len(own) == 1
            assert own[0]["status"] == "completed"
            assert own[0]["sync_status"] == "pending_status_update"
            assert own[0]["payment"]["status"] == "paid"
            assert float(own[0]["totals"]["final_price"]) == 5000
        assert (await request("&status=unknown"))[0] == 400
        assert (await request("", authorization="wrong-test-token"))[0] == 401
    finally:
        async with factory() as session:
            await session.execute(delete(Order).where(Order.user_id == owner_id))
            await session.commit()
