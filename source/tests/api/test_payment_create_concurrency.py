import asyncio
import base64
import json
import os
from urllib.error import HTTPError
from urllib.parse import urlparse
from urllib.request import Request, urlopen
from uuid import uuid4

import pytest
from sqlalchemy import delete, select

from source.db.models.order import Order
from source.db.models.payment import Payment
from source.db.models.user import User
from source.services.auth import AuthService
from source.tests.api.test_profile_address_concurrency import address_database


@pytest.mark.asyncio
@pytest.mark.parametrize("payment_status", ["pending", "waiting_for_capture", "authorized"])
async def test_parallel_payment_creation_reuses_existing_authorization(address_database, payment_status):
    api = os.environ.get("GROCERY_AUDIT_API_URL")
    provider = os.environ.get("GROCERY_AUDIT_PROVIDER_URL")
    if not api or not provider:
        pytest.skip("Requires dedicated local API and payment provider emulator")
    for url, ports in [(api, {18009, 18019}), (provider, {19109, 19120})]:
        parsed = urlparse(url)
        assert parsed.scheme == "http" and parsed.hostname in {"127.0.0.1", "localhost"}
        assert parsed.port in ports and parsed.path in {"", "/"}

    async def post(base, path, body, authorization=None, idempotency=None):
        def send():
            request = Request(base.rstrip("/") + path, method="POST", data=json.dumps(body).encode(),
                headers={"Content-Type": "application/json", **({"Authorization": authorization} if authorization else {}),
                    **({"Idempotence-Key": idempotency} if idempotency else {})})
            try:
                with urlopen(request, timeout=15) as response:
                    return response.status, json.load(response)
            except HTTPError as error:
                return error.code, json.load(error)
        return await asyncio.to_thread(send)

    factory, owner_id = address_database
    run = uuid4().hex
    try:
        async with factory() as session:
            owner = await session.get(User, owner_id)
            password = "PaymentCreation" + run + "aA1"
            owner.password_hash = AuthService().hash_password(password)
            owner.is_phone_verified = True
            order = Order(user_id=owner_id, order_number="PAYMENT-REUSE-" + run, status="pending_payment",
                payment_method="online", payment_status="authorized", delivery_type="pickup",
                customer_name=owner.name, customer_phone=owner.phone, subtotal=5000, final_price=5000, items_count=0)
            session.add(order)
            await session.flush()
            status, remote = await post(provider, "/yookassa/payments",
                {"amount": {"value": "5000.00", "currency": "RUB"}, "metadata": {"order_id": order.id}},
                "Basic " + base64.b64encode(b"audit-shop:audit-secret").decode(), run)
            assert status == 200
            payment = Payment(order_id=order.id, amount=5000, status=payment_status, provider="yookassa",
                provider_payment_id=remote["id"], payment_url=remote["confirmation"]["confirmation_url"])
            session.add(payment)
            await session.commit()
        status, login = await post(api, "/api/auth/login", {"login": owner.phone, "password": password})
        assert status == 200
        authorization = "Bearer " + login["access_token"]
        responses = await asyncio.gather(*[
            post(api, "/api/payments/create", {"order_id": order.id}, authorization) for _ in range(2)
        ])
        assert [status for status, _ in responses] == [201, 201]
        async with factory() as session:
            payments = (await session.scalars(select(Payment).where(Payment.order_id == order.id))).all()
            assert len(payments) == 1
            assert payments[0].provider_payment_id == remote["id"]
            assert payments[0].status == payment_status
        assert [body["id"] for _, body in responses] == [payment.id, payment.id]
        expected_url = remote["confirmation"]["confirmation_url"] if payment_status == "pending" else None
        for _, body in responses:
            assert body["order_id"] == order.id
            assert body["status"] == payment_status
            assert body["payment_url"] == expected_url
    finally:
        async with factory() as session:
            await session.execute(delete(Order).where(Order.user_id == owner_id))
            await session.commit()
