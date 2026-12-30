import asyncio
import base64
import json
import os
from urllib.error import HTTPError
from urllib.parse import urlparse
from urllib.request import Request, urlopen
from uuid import uuid4

import pytest
from sqlalchemy import delete

from source.db.models.choises.enum import UserRole
from source.db.models.order import Order
from source.db.models.order_item import OrderItem
from source.db.models.payment import Payment
from source.db.models.product import Product
from source.db.models.user import User
from source.services.auth import AuthService
from source.tests.api.test_profile_address_concurrency import address_database


@pytest.mark.asyncio
@pytest.mark.parametrize("role", [UserRole.ADMIN, UserRole.MANAGER])
async def test_staff_payment_void_refreshes_previously_cached_customer_data(address_database, role):
    api = os.environ.get("GROCERY_AUDIT_API_URL")
    provider = os.environ.get("GROCERY_AUDIT_PROVIDER_URL")
    if not api or not provider:
        pytest.skip("Requires dedicated local API and payment provider emulator")
    for url, ports in [(api, {18009, 18019}), (provider, {19109, 19120})]:
        parsed = urlparse(url)
        assert parsed.scheme == "http" and parsed.hostname in {"127.0.0.1", "localhost"}
        assert parsed.port in ports and parsed.path in {"", "/"}

    async def call(base, method, path, body=None, authorization=None, idempotency=None):
        def send():
            request = Request(base.rstrip("/") + path, method=method,
                data=json.dumps(body).encode() if body is not None else None,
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
    password = "StaffVoid" + run + "aA1"
    owned = {}
    try:
        async with factory() as session:
            owner = await session.get(User, owner_id)
            owner.password_hash = AuthService().hash_password(password)
            owner.is_phone_verified = True
            actor = User(name="Staff payment cache regression " + run, role=role, is_phone_verified=True,
                phone="+7996" + str(uuid4().int % 10**7).zfill(7), password_hash=AuthService().hash_password(password))
            product = Product(name="Staff payment cache regression " + run, slug="staff-void-" + run,
                price=5000, unit="шт", is_active=False)
            session.add_all([actor, product])
            await session.flush()
            owned = {"actor": actor.id, "product": product.id}
            order = Order(user_id=owner_id, order_number="STAFF-VOID-" + run, status="pending_payment",
                payment_method="online", payment_status="authorized", delivery_type="pickup",
                customer_name=owner.name, customer_phone=owner.phone, subtotal=5000, final_price=5000, items_count=1)
            session.add(order)
            await session.flush()
            session.add(OrderItem(order_id=order.id, product_id=product.id, product_name=product.name,
                product_slug=product.slug, unit="шт", product_type="piece", price=5000, quantity=1,
                total_price=5000, discount_amount=0, final_price=5000))
            status, created = await call(provider, "POST", "/yookassa/payments",
                {"amount": {"value": "5000.00", "currency": "RUB"}, "metadata": {"order_id": order.id}},
                "Basic " + base64.b64encode(b"audit-shop:audit-secret").decode(), run)
            assert status == 200 and created["status"] == "waiting_for_capture"
            payment = Payment(order_id=order.id, amount=5000, status="waiting_for_capture", provider="yookassa",
                provider_payment_id=created["id"], payment_url=created["confirmation"]["confirmation_url"])
            session.add(payment)
            await session.commit()
        tokens = []
        for phone in [owner.phone, actor.phone]:
            status, auth = await call(api, "POST", "/api/auth/login", {"login": phone, "password": password})
            assert status == 200
            tokens.append("Bearer " + auth["access_token"])
        paths = [f"/api/payments/{payment.id}", f"/api/orders/{order.id}", f"/api/orders/{order.id}/status",
            "/api/profile/orders?limit=100"]
        for path in paths:
            status, response = await call(api, "GET", path, authorization=tokens[0])
            assert status == 200
            if path == paths[0]:
                assert response["status"] == "waiting_for_capture"
            elif path == paths[1]:
                assert response["payment_status"] == "authorized"
                assert response["payment"]["can_cancel"] is True
            elif "items" in response and path == paths[-1]:
                assert next(item for item in response["items"] if item["id"] == order.id)["payment_status"] == "authorized"
            else:
                assert response["payment_status"] == "authorized"
        status, _ = await call(api, "POST", f"/api/payments/{payment.id}/cancel", {}, tokens[1])
        assert status == 200
        for path in paths:
            status, response = await call(api, "GET", path, authorization=tokens[0])
            assert status == 200
            if path == paths[0]:
                assert response["status"] == "cancelled"
            elif path == paths[1]:
                assert response["payment_status"] == "unpaid"
                assert response["payment"]["can_cancel"] is False
            elif path == paths[-1]:
                assert next(item for item in response["items"] if item["id"] == order.id)["payment_status"] == "unpaid"
            else:
                assert response["payment_status"] == "unpaid"
        async with factory() as session:
            assert (await session.get(Payment, payment.id)).status == "cancelled"
            assert (await session.get(Order, order.id)).payment_status == "unpaid"
        status, retry = await call(api, "POST", "/api/payments/create", {"order_id": order.id}, tokens[0])
        assert status in {200, 201}
        assert retry["id"] != payment.id and retry["status"] == "waiting_for_capture"
        for prefix, token in [("/api/orders", tokens[0]), ("/api/admin/orders", tokens[1])]:
            status, detail = await call(api, "GET", f"{prefix}/{order.id}", authorization=token)
            assert status == 200
            assert detail["payment"]["id"] == retry["id"]
            assert detail["payment"]["status"] == detail["payment_status"] == retry["status"]
        status, original = await call(api, "GET", paths[0], authorization=tokens[0])
        assert status == 200 and original["status"] == "cancelled" and original["payment_url"] is None
    finally:
        if owned:
            async with factory() as session:
                await session.execute(delete(Order).where(Order.user_id == owner_id))
                await session.execute(delete(Product).where(Product.id == owned["product"]))
                await session.execute(delete(User).where(User.id == owned["actor"]))
                await session.commit()
