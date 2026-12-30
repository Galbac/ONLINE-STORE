import asyncio
import hashlib
import json
from decimal import Decimal
from urllib.error import HTTPError
from urllib.request import Request, urlopen
from uuid import uuid4

import pytest
from sqlalchemy import delete, func, select

from source.db.models.order import Order
from source.db.models.user import User
from source.repositories.order import OrderRepository
from source.schemas.pydantic.order import OrderCreateRequest
from source.services.auth import AuthService
from source.tests.api.test_profile_address_concurrency import address_database
from source.tests.api.test_staff_operation_boundaries import staff_api
from source.tests.api.test_telegram_notification_channels import call


@pytest.mark.asyncio
async def test_lost_checkout_response_can_only_be_recovered_by_owner(address_database, staff_api):
    factory, user_id = address_database
    api, other = staff_api
    key = uuid4().hex

    async def request(token, *, submission=key, body=None):
        def send():
            req = Request(
                api + ("/api/orders/submission" if body is None else "/api/orders"),
                data=json.dumps(body).encode() if body is not None else None,
                headers={"Content-Type": "application/json", "Authorization": "Bearer " + token,
                         "Idempotency-Key": submission},
            )
            try:
                with urlopen(req, timeout=10) as response:
                    return response.status, json.load(response), response.headers.get("Cache-Control", "")
            except HTTPError as exc:
                return exc.code, json.load(exc), ""
        return await asyncio.to_thread(send)

    try:
        async with factory() as session:
            owner = await session.get(User, user_id)
            password = "Checkout" + uuid4().hex + "aA1"
            owner.password_hash = AuthService().hash_password(password)
            await session.commit()
            status, auth = await call(api, "/api/auth/login", "POST", {"login": owner.phone, "password": password})
            assert status == 200
            token = auth["access_token"]
            assert (await request(token))[1] == {"order": None}
            assert (await request(token, submission="x" * 129))[0] == 400
            data = dict(delivery_type="pickup", pickup_point_id=1, payment_method="on_delivery",
                        customer_name=owner.name, customer_phone=owner.phone, expected_delivery_price="0")
            # Запись со старого клиента до появления проверки состава.
            payload = OrderCreateRequest(**data).model_dump_json(exclude={"expected_items"})
            assert await OrderRepository().get_by_submission_key(session=session, user_id=user_id, key=key) is None
            order = Order(user_id=user_id, order_number="SUBMIT-" + uuid4().hex,
                          status="new", sync_status="synced", payment_method="on_delivery", payment_status="unpaid",
                          delivery_type="pickup", customer_name=owner.name, customer_phone=owner.phone,
                          subtotal=Decimal("1315.80"), final_price=Decimal("1315.80"), items_count=1,
                          idempotency_key=key, request_hash=hashlib.sha256(payload.encode()).hexdigest())
            session.add(order)
            await session.flush()
            lookup = asyncio.create_task(request(token))
            await asyncio.sleep(0.1)
            await session.commit()
            status, result, caching = await lookup
            assert status == 200 and "no-store" in caching
            assert result["order"]["id"] == order.id
            assert Decimal(result["order"]["final_price"]) == Decimal("1315.80")
            assert (await request(other))[1] == {"order": None}
            assert (await request(token, submission=uuid4().hex))[1] == {"order": None}
            assert (await request(token, body=data))[1] == result["order"]
            assert (await request(token, body={**data, "comment": "Другой заказ"}))[0] == 409
            assert await session.scalar(select(func.count()).select_from(Order).where(Order.user_id == user_id)) == 1
    finally:
        async with factory() as session:
            await session.execute(delete(Order).where(Order.user_id == user_id))
            await session.commit()
