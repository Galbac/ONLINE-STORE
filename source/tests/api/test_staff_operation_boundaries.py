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
from source.db.models.notification import Notification
from source.db.models.loyalty import LoyaltyTransaction
from source.db.models.user import User
from source.tests.api.test_profile_address_concurrency import address_database


def send(api, path, token, body, method="POST"):
    request = Request(api + path, method=method, data=json.dumps(body).encode(),
        headers={"Content-Type": "application/json", "Authorization": "Bearer " + token})
    try:
        with urlopen(request, timeout=15) as response:
            return response.status, json.load(response)
    except HTTPError as error:
        return error.code, json.load(error)


@pytest.fixture(scope="module")
def staff_api():
    api = os.environ.get("GROCERY_AUDIT_API_URL")
    if not api:
        pytest.skip("Requires dedicated local API")
    parsed = urlparse(api)
    assert parsed.scheme == "http" and parsed.hostname in {"127.0.0.1", "localhost"}
    assert parsed.port in {18009, 18019, 18020} and parsed.path in {"", "/"}
    api = api.rstrip("/")
    status, body = send(api, "/api/auth/login", "unused-test-token",
        {"login": "+79990000001", "password": "StrongPassword123"})
    assert status == 200
    return api, body["access_token"]


INVALID_TRANSITIONS = [
    (operation, initial, "online", "paid", "delivery")
    for operation, states in [
        ("start-assembly", ["pending_payment", "assembled", "ready_for_pickup", "delivering", "delivered", "completed", "cancelled", "unknown"]),
        ("complete-assembly", ["new", "confirmed", "awaiting_confirmation", "pending_payment", "ready_for_pickup", "delivering", "delivered", "completed", "cancelled"]),
        ("take-delivery", ["new", "confirmed", "awaiting_confirmation", "assembling", "ready_for_pickup", "pending_payment", "delivered", "completed", "cancelled"]),
        ("mark-delivered", ["new", "confirmed", "awaiting_confirmation", "assembling", "assembled", "ready_for_pickup", "pending_payment", "completed", "cancelled"]),
    ] for initial in states
] + [
    ("mark-delivered", "delivering", method, payment, "delivery")
    for method in ["online", "sbp"]
    for payment in ["unpaid", "pending", "authorized", "waiting_for_capture", "failed", "refunded", "partial_refunded"]
] + [
    ("take-delivery", "assembled", "on_delivery", "unpaid", "pickup"),
    ("mark-delivered", "delivering", "on_delivery", "unpaid", "pickup"),
    ("cancel", "delivered", "on_delivery", "paid", "delivery"),
    ("cancel", "completed", "online", "paid", "pickup"),
]


@pytest.mark.asyncio
@pytest.mark.parametrize("operation,initial,method,payment,delivery_type", INVALID_TRANSITIONS)
async def test_rejected_staff_operation_preserves_order_and_side_effects(address_database, staff_api, operation, initial, method, payment, delivery_type):
    factory, owner_id = address_database
    api, token = staff_api
    try:
        async with factory() as session:
            owner = await session.get(User, owner_id)
            order = Order(user_id=owner_id, order_number="STAFF-GUARD-" + uuid4().hex,
                status=initial, sync_status="synced", payment_method=method, payment_status=payment,
                delivery_type=delivery_type, customer_name=owner.name, customer_phone=owner.phone,
                subtotal=5000, final_price=5000, items_count=0)
            session.add(order)
            await session.commit()
            original_updated = order.updated_date
        status, body = await asyncio.to_thread(send, api, f"/api/admin/orders/{order.id}/{operation}", token, {})
        assert status == (400 if operation == "cancel" else 409)
        assert isinstance(body["detail"], str)
        assert "Traceback" not in json.dumps(body)
        async with factory() as session:
            stored = await session.get(Order, order.id)
            assert (stored.status, stored.payment_status, stored.sync_status, stored.updated_date) == (
                initial, payment, "synced", original_updated)
            assert stored.final_price == 5000
            for model, column, value in [(OrderStatusHistory, OrderStatusHistory.order_id, order.id),
                (Notification, Notification.user_id, owner_id), (LoyaltyTransaction, LoyaltyTransaction.order_id, order.id)]:
                assert await session.scalar(select(func.count()).select_from(model).where(column == value)) == 0
    finally:
        async with factory() as session:
            await session.execute(delete(Order).where(Order.user_id == owner_id))
            await session.commit()


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["start-assembly", "complete-assembly", "take-delivery", "mark-delivered"])
@pytest.mark.parametrize("order_id,expected", [("0", 400), ("-1", 400), ("not-an-id", 400), (str(2**63), 400), (str(2**63-1), 404)])
async def test_staff_operation_id_boundaries(staff_api, operation, order_id, expected):
    api, token = staff_api
    status, body = await asyncio.to_thread(send, api, f"/api/admin/orders/{order_id}/{operation}", token, {})
    assert status == expected
    assert "detail" in body
    assert "Traceback" not in json.dumps(body)
