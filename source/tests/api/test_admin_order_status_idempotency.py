import asyncio
from uuid import uuid4

import pytest
from sqlalchemy import delete, func, select

from source.db.models.order import Order
from source.db.models.order_status_history import OrderStatusHistory
from source.db.models.notification import Notification
from source.db.models.loyalty import LoyaltyTransaction
from source.db.models.user import User
from source.services.order_status import ORDER_STATUSES
from source.tests.api.test_profile_address_concurrency import address_database
from source.tests.api.test_staff_operation_boundaries import send, staff_api


@pytest.mark.asyncio
@pytest.mark.parametrize("status", sorted(ORDER_STATUSES))
async def test_repeated_current_admin_status_does_not_append_events_or_requeue(address_database, staff_api, status):
    factory, owner_id = address_database
    api, token = staff_api
    try:
        async with factory() as session:
            owner = await session.get(User, owner_id)
            order = Order(user_id=owner_id, order_number="ADMIN-REPEAT-" + uuid4().hex,
                status=status, sync_status="synced", payment_method="on_delivery", payment_status="paid",
                delivery_type="pickup", customer_name=owner.name, customer_phone=owner.phone,
                subtotal=5000, final_price=5000, items_count=0)
            session.add(order)
            await session.commit()
            original_updated = order.updated_date
        for _ in range(2):
            http_status, body = await asyncio.to_thread(send, api, f"/api/admin/orders/{order.id}/status", token,
                {"status": status, "comment": "Повтор сетевого запроса"}, "PATCH")
            assert http_status == 200
            assert body["status"] == status
        async with factory() as session:
            stored = await session.get(Order, order.id)
            assert (stored.status, stored.sync_status, stored.updated_date) == (status, "synced", original_updated)
            assert stored.final_price == 5000
            assert stored.payment_status == "paid"
            for model, column, value in [(OrderStatusHistory, OrderStatusHistory.order_id, order.id),
                (Notification, Notification.user_id, owner_id), (LoyaltyTransaction, LoyaltyTransaction.order_id, order.id)]:
                assert await session.scalar(select(func.count()).select_from(model).where(column == value)) == 0
    finally:
        async with factory() as session:
            await session.execute(delete(Order).where(Order.user_id == owner_id))
            await session.commit()
