import asyncio
import base64
import json
import os
from urllib.error import HTTPError
from urllib.parse import urlparse
from urllib.request import Request, urlopen
from uuid import uuid4

import pytest
from sqlalchemy import delete, func, select

from source.db.models.order import Order
from source.db.models.payment import Payment
from source.db.models.notification import Notification
from source.db.models.user import User
from source.services.auth import AuthService
from source.tests.api.test_profile_address_concurrency import address_database


@pytest.mark.asyncio
@pytest.mark.parametrize("settlement", ["confirm", "detail", "parallel_confirm", "parallel_detail", "detail_webhook_race"])
async def test_payment_settlement_notifies_once_and_requeues_synced_order(address_database, settlement):
    api = os.environ.get("GROCERY_AUDIT_API_URL")
    provider = os.environ.get("GROCERY_AUDIT_PROVIDER_URL")
    if not api or not provider:
        pytest.skip("Requires dedicated local API and payment provider emulator")
    for url, ports in [(api, {18019}), (provider, {19120})]:
        parsed = urlparse(url)
        assert parsed.scheme == "http" and parsed.hostname in {"127.0.0.1", "localhost"}
        assert parsed.port in ports and parsed.path in {"", "/"}

    async def call(base, method, path, body=None, authorization=None):
        def send():
            request = Request(base.rstrip("/") + path, method=method,
                data=json.dumps(body).encode() if body is not None else None,
                headers={"Content-Type": "application/json", **({"Authorization": authorization} if authorization else {}),
                    **({"Idempotence-Key": uuid4().hex} if base == provider and method == "POST" else {})})
            try:
                with urlopen(request, timeout=15) as response:
                    return response.status, json.load(response)
            except HTTPError as error:
                return error.code, json.load(error)
        return await asyncio.to_thread(send)

    factory, owner_id = address_database
    password = "Settlement" + uuid4().hex + "aA1"
    provider_auth = "Basic " + base64.b64encode(b"audit-shop:audit-secret").decode()
    try:
        async with factory() as session:
            owner = await session.get(User, owner_id)
            owner.password_hash = AuthService().hash_password(password)
            order = Order(user_id=owner_id, order_number="SETTLEMENT-" + uuid4().hex,
                status="pending_payment", sync_status="synced", payment_method="online", payment_status="waiting_for_capture",
                delivery_type="pickup", customer_name=owner.name, customer_phone=owner.phone,
                subtotal=5000, final_price=5000, items_count=0)
            session.add(order)
            await session.flush()
            status, remote = await call(provider, "POST", "/yookassa/payments",
                {"amount": {"value": "5000.00", "currency": "RUB"}, "metadata": {"order_id": order.id}}, provider_auth)
            assert status == 200 and remote["status"] == "waiting_for_capture"
            payment = Payment(order_id=order.id, amount=5000, status="waiting_for_capture", provider="yookassa",
                provider_payment_id=remote["id"], payment_url=remote["confirmation"]["confirmation_url"])
            session.add(payment)
            await session.commit()
        status, auth = await call(api, "POST", "/api/auth/login", {"login": owner.phone, "password": password})
        assert status == 200
        token = "Bearer " + auth["access_token"]
        for suffix in ["", "?unread_only=true"]:
            status, empty = await call(api, "GET", "/api/notifications" + suffix, authorization=token)
            assert status == 200 and empty["total"] == 0
        status, detail = await call(api, "GET", f"/api/orders/{order.id}", authorization=token)
        assert status == 200 and detail["payment"]["can_confirm"] is True
        assert detail["payment"]["payment_url"] is None
        if settlement in {"confirm", "parallel_confirm"}:
            if settlement == "parallel_confirm":
                results = await asyncio.gather(*[
                    call(api, "POST", f"/api/payments/{payment.id}/confirm", {}, token) for _ in range(2)
                ])
                assert sorted(code for code, _ in results) == [200, 409]
                status, captured = next(result for result in results if result[0] == 200)
            else:
                status, captured = await call(api, "POST", f"/api/payments/{payment.id}/confirm", {}, token)
        else:
            status, _ = await call(provider, "POST", f"/yookassa/payments/{remote['id']}/capture", {}, provider_auth)
            assert status == 200
            if settlement == "parallel_detail":
                results = await asyncio.gather(*[
                    call(api, "GET", f"/api/payments/{payment.id}", authorization=token) for _ in range(2)
                ])
                assert [code for code, _ in results] == [200, 200]
                status, captured = results[0]
            elif settlement == "detail_webhook_race":
                _, paid = await call(provider, "GET", f"/yookassa/payments/{remote['id']}", authorization=provider_auth)
                detail, webhook = await asyncio.gather(
                    call(api, "GET", f"/api/payments/{payment.id}", authorization=token),
                    call(api, "POST", "/api/payments/webhook", {"event": "payment.succeeded", "object": paid}),
                )
                assert webhook[0] == 200
                status, captured = detail
            else:
                status, captured = await call(api, "GET", f"/api/payments/{payment.id}", authorization=token)
        assert status == 200 and captured["status"] == "paid"
        status, detail = await call(api, "GET", f"/api/orders/{order.id}", authorization=token)
        assert status == 200 and detail["payment"]["can_confirm"] is False
        assert detail["payment"]["status"] == "paid"
        async with factory() as session:
            stored = await session.get(Order, order.id)
            assert (stored.status, stored.payment_status) == ("new", "paid")
            assert await session.scalar(select(func.count()).select_from(Notification).where(Notification.user_id == owner_id, Notification.type == "payment")) == 1
            assert stored.sync_status == "pending"
        for suffix in ["", "?unread_only=true"]:
            status, notices = await call(api, "GET", "/api/notifications" + suffix, authorization=token)
            assert status == 200 and notices["total"] == 1 and notices["unread_count"] == 1
            assert order.order_number in notices["items"][0]["title"]
        status, remote_paid = await call(provider, "GET", f"/yookassa/payments/{remote['id']}", authorization=provider_auth)
        assert status == 200
        for _ in range(2):
            status, _ = await call(api, "POST", "/api/payments/webhook", {"event": "payment.succeeded", "object": remote_paid})
            assert status == 200
        status, _ = await call(api, "GET", f"/api/payments/{payment.id}", authorization=token)
        assert status == 200
        async with factory() as session:
            assert await session.scalar(select(func.count()).select_from(Notification).where(Notification.user_id == owner_id, Notification.type == "payment")) == 1
    finally:
        async with factory() as session:
            await session.execute(delete(Order).where(Order.user_id == owner_id))
            await session.commit()
