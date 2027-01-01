from uuid import uuid4

import pytest
from sqlalchemy import text

from source.db.models import Feedback, FeedbackReply, Notification, Order, PickupPoint, User
from source.db.models.choises.enum import UserRole
from source.services import mobile_push
from source.services.app_badge import badge_count, read_chat, read_order
from source.tests.api.test_mobile_push import add_device, address_database, request, staff_api


@pytest.mark.asyncio
async def test_shared_work_and_individual_messages(address_database, monkeypatch):
    factory, uid = address_database
    async with factory() as s:
        store, other = PickupPoint(name="Тест"), PickupPoint(name="Другой")
        s.add_all([store, other])
        await s.flush()

        def staff(role, branch=store):
            return User(role=role, name="Работник", phone=str(uuid4().int)[:15], assigned_pickup_point_id=branch.id)

        manager, colleague = staff(UserRole.MANAGER), staff(UserRole.ADMIN)
        picker, courier = staff(UserRole.PICKER), staff(UserRole.COURIER)
        outsider = staff(UserRole.MANAGER, other)
        s.add_all([manager, colleague, picker, courier, outsider])
        await s.flush()
        await add_device(s, manager)
        await add_device(s, manager)
        orders = [Order(user_id=uid, order_number=str(uuid4()), status="new", delivery_type="delivery",
                        final_price=100, customer_name="Тест", customer_phone="123", fulfilling_store_id=store.id) for _ in range(2)]
        s.add_all(orders)
        await s.flush()
        order = orders[0]
        ticket = Feedback(user_id=uid, name="Тест", order_id=order.id, subject="Вопрос", message="1")
        s.add(ticket)
        await s.flush()
        replies = [FeedbackReply(feedback_id=ticket.id, from_support=False, message=m) for m in ("2", "3")]
        s.add_all(replies)
        await s.flush()
        assert await badge_count(s, manager.id) == await badge_count(s, colleague.id) == 5
        assert await badge_count(s, outsider.id) == await badge_count(s, picker.id) == 0
        await read_chat(s, manager.id, ticket.id, replies[0].id)
        assert await badge_count(s, manager.id) == 3
        await read_chat(s, manager.id, ticket.id, replies[1].id)
        await read_order(s, manager.id, order.id, "new", None, "pending")
        assert await badge_count(s, manager.id) == 2
        assert await badge_count(s, colleague.id) == 5
        order.status = "confirmed"
        await s.flush()
        assert await badge_count(s, manager.id) == 1
        assert await badge_count(s, colleague.id) == 4
        assert await badge_count(s, picker.id) == 1
        order.status = "assembled"
        await s.flush()
        assert await badge_count(s, picker.id) == 0
        assert await badge_count(s, courier.id) == 1
        order.status = "delivering"
        order.payment_status = "failed"
        order.sync_status = "error"
        await s.flush()
        assert await badge_count(s, courier.id) == 0
        await read_order(s, manager.id, order.id, "assembled", None, "pending")
        assert await badge_count(s, manager.id) == 3
        await read_order(s, manager.id, order.id, "delivering", "failed", "error")
        assert await badge_count(s, manager.id) == 1
        order.status = "cancelled"
        await s.flush()
        assert await badge_count(s, manager.id) == 2
        colleague.assigned_pickup_point_id = other.id
        await s.flush()
        assert await badge_count(s, colleague.id) == 0
        manager.role = UserRole.CONTENT_MANAGER
        await s.flush()
        assert await badge_count(s, manager.id) == 0

        sent = []
        monkeypatch.setattr(mobile_push.settings.fcm, "project_id", "mock")
        monkeypatch.setattr(mobile_push, "send_fcm", lambda job: sent.append(mobile_push.fcm_payload(job)["message"]) or "sent")
        await s.execute(text("UPDATE push_jobs SET status='skipped' WHERE user_id<>:uid OR kind<>'badge'"), {"uid": manager.id})
        await s.execute(text("UPDATE push_jobs SET due=now() WHERE kind='badge'"))
        while await mobile_push.deliver_next(s):
            pass
        assert len(sent) == 2
        for message in sent:
            assert message["apns"]["payload"]["aps"] == {"badge": 0}
            assert "notification" not in message


@pytest.mark.asyncio
async def test_customer_inbox_and_support_are_independent(address_database):
    factory, uid = address_database
    async with factory() as s:
        ticket = Feedback(user_id=uid, name="Тест", subject="Вопрос", message="Мой вопрос")
        notice = Notification(user_id=uid, type="order", title="Заказ", message="Готов")
        s.add_all([ticket, notice])
        await s.flush()
        assert await badge_count(s, uid) == 1
        reply = FeedbackReply(feedback_id=ticket.id, from_support=True, message="Ответ")
        s.add(reply)
        await s.flush()
        assert await badge_count(s, uid) == 2
        await read_chat(s, uid + 1, ticket.id, reply.id)
        assert await badge_count(s, uid) == 2
        await read_chat(s, uid, ticket.id, reply.id)
        await read_chat(s, uid, ticket.id, reply.id)
        assert await badge_count(s, uid) == 1
        notice.is_read = True
        await s.flush()
        assert await badge_count(s, uid) == 0


@pytest.mark.asyncio
async def test_badge_api_uses_only_logged_in_account(address_database, staff_api):
    from source.services.auth import AuthService

    api, admin = staff_api
    factory, uid = address_database
    path = "notifications/badge"
    await request(api, "GET", path, expected=401)
    async with factory.begin() as s:
        token = (await AuthService().issue_session(session=s, user=await s.get(User, uid))).access_token
        ticket = Feedback(user_id=uid, name="Тест", subject="Чат", message="Текст")
        s.add(ticket)
        await s.flush()
        reply = FeedbackReply(feedback_id=ticket.id, from_support=True, message="Ответ")
        s.add(reply)
        await s.flush()
    try:
        assert await request(api, "GET", path, token) == {"count": 1}
        body = {"ticket_id": ticket.id, "through_reply": reply.id}
        await request(api, "PATCH", path, admin, body)
        assert await request(api, "GET", path, token) == {"count": 1}
        assert await request(api, "PATCH", path, token, body) == {"count": 0}
        assert await request(api, "GET", path, token) == {"count": 0}
    finally:
        async with factory.begin() as s:
            await s.execute(text("DELETE FROM feedbacks WHERE id=:ticket"), {"ticket": ticket.id})
