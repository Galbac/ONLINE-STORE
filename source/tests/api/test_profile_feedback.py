from uuid import uuid4

import pytest
from sqlalchemy import delete

from source.db.models.feedback import Feedback
from source.db.models.order import Order
from source.tests.api.test_profile_address_concurrency import address_database
from source.tests.api.test_staff_operation_boundaries import staff_api
from source.tests.api.test_telegram_notification_channels import call


@pytest.mark.asyncio
async def test_profile_feedback_uses_session_not_contact_fields(address_database, staff_api):
    factory, other_id = address_database
    api, admin = staff_api
    endpoint = "/api/profile/feedback"
    payload = {"name": "Покупатель", "subject": uuid4().hex, "message": "Вопрос о заказе"}
    status, auth = await call(api, "/api/auth/login", "POST", {
        "channel": "app", "login": "+79990000003", "password": "StrongPassword123",
    })
    assert status == 200
    token = auth["access_token"]
    assert (await call(api, endpoint))[0] == 401
    assert (await call(api, endpoint, "POST", payload))[0] == 401
    async with factory() as session:
        order = Order(user_id=other_id, order_number=uuid4().hex, status="new", delivery_type="pickup",
                      customer_name="Test", customer_phone="+79990000003", subtotal=100, final_price=100, items_count=1)
        session.add(order)
        await session.commit()
    try:
        status, _ = await call(api, endpoint, "POST", {**payload, "order_id": order.id}, token)
        assert status == 400
        status, guest = await call(api, "/api/feedback", "POST", payload)
        assert status == 201
        status, ticket = await call(api, endpoint, "POST", {**payload, "user_id": other_id}, token)
        assert status == 201
        status, history = await call(api, endpoint + "?limit=1", token=token)
        assert status == 200 and history["items"][0]["id"] == ticket["id"]
        assert history["items"][0]["status"] == "new"
        for viewer in (token, admin):
            status, records = await call(api, endpoint, token=viewer)
            assert status == 200
            ids = {i["id"] for i in records["items"]}
            assert (ticket["id"] in ids) == (viewer == token)
            assert guest["id"] not in ids
    finally:
        async with factory() as session:
            await session.execute(delete(Feedback).where(Feedback.subject == payload["subject"]))
            await session.execute(delete(Order).where(Order.id == order.id))
            await session.commit()
