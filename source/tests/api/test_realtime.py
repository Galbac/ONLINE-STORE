import asyncio
import base64
import io
import json
from uuid import uuid4

import pytest
import websockets
from PIL import Image
from sqlalchemy import delete

from source.db.models import Feedback, FeedbackReply, Notification, Order, User
from source.services.auth import AuthService
from source.tests.api.test_telegram_notification_channels import call
from source.tests.api import test_profile_address_concurrency, test_staff_operation_boundaries

address_database = test_profile_address_concurrency.address_database
staff_api = test_staff_operation_boundaries.staff_api


async def join(socket, token):
    await socket.send(json.dumps({"token": token}))
    assert json.loads(await asyncio.wait_for(socket.recv(), 6)) == {"ready": True}


async def receive(socket):
    return json.loads(await asyncio.wait_for(socket.recv(), 3))


@pytest.mark.asyncio
async def test_live_support_commit_rollback_and_block(address_database, staff_api):
    factory, uid = address_database
    api, admin = staff_api
    url = api.replace("http:", "ws:") + "/api/ws"
    async with factory.begin() as s:
        user = await s.get(User, uid)
        pair = await AuthService().issue_session(session=s, user=user)
        ticket = Feedback(user_id=uid, name="Test", subject="Test", message="private")
        s.add(ticket)
    try:
        async with (
            websockets.connect(url) as customer,
            websockets.connect(url) as operator,
            websockets.connect(url) as guest,
        ):
            await join(customer, pair.access_token)
            await join(operator, admin)
            await join(guest, "")
            async with factory() as s:
                s.add(Notification(user_id=uid, type="order", title="rollback", message="private"))
                await s.flush()
                await s.rollback()
            async with factory.begin() as s:
                for _ in range(2):
                    s.add(FeedbackReply(feedback_id=ticket.id, message="secret", from_support=True))
                await s.flush()
                with pytest.raises(TimeoutError):
                    await asyncio.wait_for(customer.recv(), 0.5)
            assert await receive(customer) == {"topics": ["support"]}
            assert await receive(operator) == {"topics": ["staff-support"]}
            with pytest.raises(TimeoutError):
                await asyncio.wait_for(guest.recv(), 0.4)
            admin_reply = f"/api/admin/feedback/{ticket.id}/reply"
            thread = f"/api/profile/feedback/{ticket.id}"
            status, data = await call(api, admin_reply, "POST", {"message": "Собрали", "send_email": False}, admin)
            assert status == 200 and data["status"] == "resolved"
            assert "support" in (await receive(customer))["topics"]
            assert await receive(operator) == {"topics": ["staff-support"]}
            assert (await call(api, thread, token=pair.access_token))[1]["replies"][-1]["message"] == "Собрали"
            status, data = await call(api, thread + "/reply", "POST", {"message": "Спасибо"}, pair.access_token)
            assert status == 200 and data["status"] == "new"
            assert await receive(operator) == {"topics": ["staff-support"]}
            assert await receive(customer) == {"topics": ["support"]}
            async with factory.begin() as s:
                (await s.get(User, uid)).is_blocked = True
            with pytest.raises(websockets.ConnectionClosed) as closed:
                await receive(customer)
            assert closed.value.rcvd.code == 4401
    finally:
        async with factory.begin() as s:
            await s.execute(delete(FeedbackReply).where(FeedbackReply.feedback_id == ticket.id))
            await s.execute(delete(Feedback).where(Feedback.id == ticket.id))


@pytest.mark.asyncio
@pytest.mark.parametrize("data,code", [({}, 4400), ({"token": "invalid"}, 4401)])
async def test_invalid_handshake(staff_api, data, code):
    api, _ = staff_api
    async with websockets.connect(api.replace("http:", "ws:") + "/api/ws") as socket:
        await socket.send(json.dumps(data))
        with pytest.raises(websockets.ConnectionClosed) as closed:
            await receive(socket)
        assert closed.value.rcvd.code == code


@pytest.mark.asyncio
async def test_order_and_private_events_are_routed_separately(address_database, staff_api):
    factory, uid = address_database
    api, admin = staff_api
    url = api.replace("http:", "ws:") + "/api/ws"
    async with factory.begin() as s:
        user = await s.get(User, uid)
        pair = await AuthService().issue_session(session=s, user=user)
    try:
        async with websockets.connect(url) as customer, websockets.connect(url) as operator:
            await join(customer, pair.access_token)
            await join(operator, admin)
            async with factory.begin() as s:
                s.add(Order(
                    user_id=uid, order_number="WS-" + uuid4().hex,
                    status="pending", sync_status="synced", payment_method="on_delivery",
                    payment_status="unpaid", delivery_type="pickup", customer_name=user.name,
                    customer_phone=user.phone, subtotal=5000, final_price=5000, items_count=0,
                ))
                s.add(Notification(user_id=uid, type="order", title="Проверка", message="private"))
            assert await receive(customer) == {"topics": ["notifications", "orders"]}
            assert await receive(operator) == {"topics": ["staff-orders"]}
    finally:
        async with factory.begin() as s:
            await s.execute(delete(Order).where(Order.user_id == uid))
            await s.execute(delete(Notification).where(Notification.user_id == uid))


@pytest.mark.asyncio
async def test_cross_origin_denied(staff_api):
    api, _ = staff_api
    with pytest.raises(websockets.exceptions.InvalidStatus) as error:
        async with websockets.connect(api.replace("http:", "ws:") + "/api/ws", origin="https://other.invalid"):
            pytest.fail("unexpected cross-origin connection")
    assert error.value.response.status_code == 403


@pytest.mark.asyncio
async def test_support_commands_stay_private(address_database, staff_api):
    factory, uid = address_database
    api, admin = staff_api
    url = api.replace("http:", "ws:") + "/api/ws"
    async with factory.begin() as s:
        pair = await AuthService().issue_session(session=s, user=await s.get(User, uid))

    async def command(ws, action, ticket=None, **data):
        await ws.send(json.dumps({"request_id": 25, "support": action, "feedback_id": ticket, "data": data}))
        while True:
            response = await receive(ws)
            if "topics" in response:
                assert set(response) == {"topics"}
                continue
            assert response["request_id"] == 25
            return response

    ticket = None
    try:
        async with (
            websockets.connect(url) as customer,
            websockets.connect(url) as staff,
            websockets.connect(url) as guest,
        ):
            await join(customer, pair.access_token)
            await join(staff, admin)
            await join(guest, "")
            created = await command(customer, "create", name="Тест", subject="Доставка", message="Время доставки?")
            ticket = created["data"]["id"]
            assert (await command(guest, "thread", ticket))["status"] == 401
            assert (await command(staff, "thread", ticket))["status"] == 404
            assert (await command(staff, "reply", ticket, message="Чужое"))["status"] == 404
            assert (await command(customer, "staff_list"))["status"] == 403
            assert (await command(customer, "staff_reply", ticket, message="Ответ"))["status"] == 403
            assert (await command(customer, "list", limit=1))["data"]["items"][0]["id"] == ticket
            assert (await command(staff, "staff_list", q="Доставка"))["data"]["items"][0]["id"] == ticket
            assert (await command(staff, "staff_status", ticket, status="in_progress"))["data"]["status"] == "in_progress"
            answer = await command(staff, "staff_reply", ticket, message="После 15", send_email=False)
            assert answer["data"]["status"] == "resolved"
            assert (await command(customer, "thread", ticket))["data"]["replies"][0]["message"] == "После 15"
            assert (await command(customer, "reply", ticket, message=" "))["status"] == 422
            reply = await command(customer, "reply", ticket, message="Спасибо")
            assert [r["from_support"] for r in reply["data"]["replies"]] == [True, False]
            assert (await command(staff, "staff_list"))["data"]["items"][0]["replies"][1]["message"] == "Спасибо"

            png = io.BytesIO()
            Image.new("RGB", (48, 36), (8, 120, 75)).save(png, format="PNG")
            photo = {"filename": "товар.png", "mime_type": "image/png",
                     "content_base64": base64.b64encode(png.getvalue()).decode()}
            bad = dict(photo, content_base64="broken")
            assert (await command(customer, "reply", ticket, attachments=[photo, bad]))["status"] == 400
            assert (await command(customer, "reply", ticket, attachments=[photo] * 4))["status"] == 422
            message_id = str(uuid4())
            for _ in range(2):
                sent = await command(customer, "reply", ticket, client_message_id=message_id, attachments=[photo] * 3)
                assert len(sent["data"]["replies"]) == 3
                assert not sent["data"]["attachments"]
                last = sent["data"]["replies"][-1]
                assert last["message"] == "" and not last["from_support"]
                assert len({item["id"] for item in last["attachments"]}) == 3
                assert all(item["mime_type"] == "image/webp" and "content_base64" not in item for item in last["attachments"])
            answered = await command(staff, "staff_reply", ticket, message="Проверьте фото", attachments=[photo], send_email=False)
            assert answered["data"]["status"] == "resolved"
            assert answered["data"]["replies"][-1]["attachments"][0]["filename"] == "товар.webp"
            assert (await command(customer, "thread", ticket))["data"]["replies"] == answered["data"]["replies"]
            retried = await command(customer, "reply", ticket, client_message_id=message_id, attachments=[photo] * 3)
            assert retried["data"]["status"] == "resolved" and len(retried["data"]["replies"]) == 4
            results = await command(staff, "staff_list", with_photos=True, feedback_id=ticket)
            assert results["data"]["total"] == 1
            with pytest.raises(TimeoutError):
                await asyncio.wait_for(guest.recv(), 0.4)
    finally:
        if ticket:
            async with factory.begin() as s:
                await s.execute(delete(FeedbackReply).where(FeedbackReply.feedback_id == ticket))
                await s.execute(delete(Feedback).where(Feedback.id == ticket))
