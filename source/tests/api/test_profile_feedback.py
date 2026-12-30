import asyncio
import base64
from io import BytesIO
from urllib.parse import urlencode
from urllib.request import Request, urlopen
from uuid import uuid4

import pytest
from PIL import Image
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
        url = f"{endpoint}/{ticket['id']}"
        staff_url = f"/api/admin/feedback/{ticket['id']}/reply"
        answer = {"message": " Готово ", "send_email": False}
        assert ticket["can_reply_in_app"] and not guest["can_reply_in_app"]
        assert (await call(api, url))[0] == 401
        assert (await call(api, url, token=admin))[0] == 404
        assert (await call(api, url + "/reply", "POST", answer, admin))[0] == 404
        assert (await call(api, f"/api/admin/feedback/{guest['id']}/reply", "POST", answer, admin))[0] == 400
        assert (await call(api, staff_url, "POST", {"message": "Письмо"}, admin))[0] == 400
        status, result = await call(api, staff_url, "POST", answer, admin)
        assert status == 200 and result["status"] == "resolved"
        assert result["replies"][0]["message"] == "Готово"
        status, errors = await call(api, url + "/reply", "POST", {"message": " "}, token)
        assert status == 400 and errors["detail"][0]["loc"] == ["body", "message"]
        status, result = await call(api, url + "/reply", "POST", {"message": "Уточнение", "from_support": True}, token)
        assert status == 200 and result["status"] == "new"
        assert [r["from_support"] for r in result["replies"]] == [True, False]
        assert (await call(api, url, token=token))[1]["replies"] == result["replies"]
        assert (await call(api, endpoint, token=token))[1]["items"][0]["replies"] == result["replies"]
    finally:
        async with factory() as session:
            await session.execute(delete(Feedback).where(Feedback.subject == payload["subject"]))
            await session.execute(delete(Order).where(Order.id == order.id))
            await session.commit()


@pytest.mark.asyncio
async def test_feedback_shows_the_customers_order_number_and_matches_it_in_staff_search(address_database, staff_api):
    factory, _ = address_database
    api, admin = staff_api
    status, auth = await call(api, "/api/auth/login", "POST", {
        "channel": "app", "login": "+79990000003", "password": "StrongPassword123",
    })
    assert status == 200
    token = auth["access_token"]
    status, me = await call(api, "/api/auth/me", token=token)
    assert status == 200
    async with factory() as session:
        order = Order(user_id=me["id"], order_number=f"ORD-{uuid4().hex[:12]}", status="completed",
                      delivery_type="pickup", customer_name="Test", customer_phone=me["phone"],
                      subtotal=100, final_price=100, items_count=1)
        session.add(order)
        await session.commit()
    payload = {"name": "Покупатель", "subject": uuid4().hex, "message": "Нужен чек", "order_id": order.id}
    try:
        status, ticket = await call(api, "/api/profile/feedback", "POST", payload, token)
        assert status == 201 and ticket["order_number"] == order.order_number
        status, data = await call(api, "/api/feedback", "POST", {**payload, "email": "qa@example.com"})
        assert status == 201 and data.get("order_number") is None
        status, found = await call(api, "/api/admin/feedback?q=" + order.order_number.lower(), token=admin)
        assert status == 200 and [entry["id"] for entry in found["items"]] == [ticket["id"]]
        assert found["items"][0]["order_number"] == order.order_number
        reply = f"Проверяем позицию {uuid4().hex} 25%"
        status, updated = await call(api, f"/api/admin/feedback/{ticket['id']}/reply", "POST", {
            "message": reply, "send_email": False,
        }, admin)
        assert status == 200 and updated["order_number"] == order.order_number
        for q in (f"№ {order.order_number.lower()}", f"№ #POB-{ticket['id']:06}", reply):
            status, found = await call(api, "/api/admin/feedback?" + urlencode({"q": q}), token=admin)
            assert status == 200 and [entry["id"] for entry in found["items"]] == [ticket["id"]], q
            assert found["total"] == 1 and sum(found["status_counts"].values()) == 1
        status, history = await call(api, "/api/profile/feedback", token=token)
        assert status == 200 and history["items"][0]["order_number"] == order.order_number
    finally:
        async with factory() as session:
            await session.execute(delete(Feedback).where(Feedback.subject == payload["subject"]))
            await session.execute(delete(Order).where(Order.id == order.id))
            await session.commit()


@pytest.mark.asyncio
async def test_feedback_image_is_private_to_its_owner_and_support(address_database, staff_api):
    factory, _ = address_database
    api, admin = staff_api
    status, auth = await call(api, "/api/auth/login", "POST", {
        "channel": "app", "login": "+79990000003", "password": "StrongPassword123",
    })
    assert status == 200
    token = auth["access_token"]
    photo = BytesIO()
    Image.new("RGB", (32, 16), (36, 84, 165)).save(photo, "PNG")
    subject = uuid4().hex
    payload = {
        "name": "Покупатель", "subject": subject, "message": "Вопрос о товаре",
        "attachments": [{"filename": "Продукт.png", "mime_type": "image/png",
                         "content_base64": base64.b64encode(photo.getvalue()).decode()}],
    }

    def read(path, bearer):
        with urlopen(Request(api.rstrip("/") + path, headers={"Authorization": f"Bearer {bearer}"}), timeout=10) as response:
            assert response.headers["Content-Type"] == "image/webp"
            assert response.headers["Cache-Control"] == "private, no-store"
            assert response.headers["X-Content-Type-Options"] == "nosniff"
            return response.read()

    try:
        status, ticket = await call(api, "/api/profile/feedback", "POST", payload, token)
        assert status == 201
        status, guest = await call(api, "/api/feedback", "POST", payload)
        assert status == 201
        attachment = ticket["attachments"][0]["id"]
        path = f"/api/profile/feedback/{ticket['id']}/attachments/{attachment}"
        guest_path = f"/api/profile/feedback/{guest['id']}/attachments/{guest['attachments'][0]['id']}"
        assert (await call(api, path))[0] == 401
        assert (await call(api, path, token=admin))[0] == 404
        assert (await call(api, guest_path, token=token))[0] == 404
        assert (await call(api, f"/api/profile/feedback/{guest['id']}/attachments/{attachment}", token=token))[0] == 404
        assert (await call(api, f"/api/profile/feedback/{ticket['id']}/attachments/{guest['attachments'][0]['id']}", token=token))[0] == 404
        owner_copy = await asyncio.to_thread(read, path, token)
        assert Image.open(BytesIO(owner_copy)).size == (32, 16)
        assert owner_copy == await asyncio.to_thread(read, path.replace("/profile/", "/admin/"), admin)
        assert owner_copy == await asyncio.to_thread(read, path + "?preview=true", token)

        large = BytesIO()
        Image.effect_noise((960, 720), 40).save(large, "JPEG", quality=90)
        reply = {
            "attachments": [{"filename": "фото.jpg", "mime_type": "image/jpeg",
                             "content_base64": base64.b64encode(large.getvalue()).decode()}],
            "client_message_id": str(uuid4()),
        }
        url = f"/api/profile/feedback/{ticket['id']}/reply"
        left, right = await asyncio.gather(*(call(api, url, "POST", reply, token) for _ in range(2)))
        assert left[0] == right[0] == 200 and left[1]["replies"] == right[1]["replies"]
        assert left[1]["attachments"] == ticket["attachments"]
        first, = left[1]["replies"]
        picture, = first["attachments"]
        assert picture["id"] != attachment and picture["mime_type"] == "image/webp"
        address = f"/api/profile/feedback/{ticket['id']}/attachments/{picture['id']}"
        full = await asyncio.to_thread(read, address, token)
        preview = await asyncio.to_thread(read, address + "?preview=true", token)
        assert len(preview) < len(full) == picture["size"]
        assert Image.open(BytesIO(full)).size == (960, 720)
        assert Image.open(BytesIO(preview)).size == (400, 300)
        assert preview == await asyncio.to_thread(read, address.replace("/profile/", "/admin/") + "?preview=true", admin)
        assert (await call(api, address + "?preview=true", token=admin))[0] == 404
        assert (await call(api, address, token=admin))[0] == 404
        assert (await call(api, f"/api/admin/feedback/{guest['id']}/reply", "POST", reply, admin))[0] == 400
        bad = dict(reply, client_message_id=str(uuid4()), send_email=True)
        assert (await call(api, url.replace("/profile/", "/admin/"), "POST", bad, admin))[0] == 400
    finally:
        async with factory() as session:
            await session.execute(delete(Feedback).where(Feedback.subject == subject))
            await session.commit()
