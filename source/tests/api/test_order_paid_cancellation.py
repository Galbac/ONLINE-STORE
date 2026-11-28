import asyncio
import json
import os
from urllib.error import HTTPError
from urllib.parse import urlparse
from urllib.request import Request, urlopen
from uuid import uuid4

import pytest
from sqlalchemy import delete, select

from source.db.models.order import Order
from source.db.models.choises.enum import UserRole
from source.db.models.order_item import OrderItem
from source.db.models.payment import Payment
from source.db.models.pickup_point import PickupPoint
from source.db.models.product import Product
from source.db.models.product_stock import ProductStock
from source.db.models.refund import Refund
from source.db.models.user import User
from source.services.auth import AuthService
from source.tests.api.test_profile_address_concurrency import address_database


@pytest.mark.asyncio
@pytest.mark.parametrize("method", ["online", "sbp"])
@pytest.mark.parametrize("payment_status", ["paid", "partial_refunded", "pending", "waiting_for_capture", "authorized"])
@pytest.mark.parametrize("actor", ["customer", "admin"])
async def test_customer_cancel_preserves_captured_payment_and_reserved_stock(address_database, method, payment_status, actor):
    api = os.environ.get("GROCERY_AUDIT_API_URL")
    if not api:
        pytest.skip("Requires the dedicated audit API with automatic refunds disabled")
    parsed = urlparse(api)
    assert parsed.scheme == "http" and parsed.hostname in {"127.0.0.1", "localhost"}
    assert parsed.port in {18009, 18019} and parsed.path in {"", "/"}
    factory, user_id = address_database

    async def call(path, body, token=None):
        def send():
            request = Request(api.rstrip("/") + "/api" + path, method="POST", data=json.dumps(body).encode(),
                headers={"Content-Type": "application/json", **({"Authorization": "Bearer " + token} if token else {})})
            try:
                with urlopen(request, timeout=15) as response:
                    return response.status, json.load(response)
            except HTTPError as error:
                return error.code, json.load(error)
        return await asyncio.to_thread(send)

    run = uuid4().hex
    owned = {}
    try:
        async with factory() as session:
            user = await session.get(User, user_id)
            password = "CapturedOrder" + run + "aA1"
            user.password_hash = AuthService().hash_password(password)
            user.is_phone_verified = True
            user.role = UserRole.ADMIN if actor == "admin" else UserRole.CUSTOMER
            product = Product(name="Captured cancellation regression " + run, slug="captured-cancel-" + run,
                price=5000, unit="шт", is_active=False, stock_quantity=9, reserved_quantity=1)
            point = PickupPoint(name="Captured cancellation regression " + run, city=run, address="Контрольная, 1")
            session.add_all([product, point])
            await session.flush()
            owned = {"product": product.id, "point": point.id}
            stock = ProductStock(product_id=product.id, pickup_point_id=point.id, stock_quantity=9, reserved_quantity=1)
            order = Order(user_id=user_id, order_number="CAPTURED-" + run, status="confirmed", payment_method=method,
                payment_status=payment_status, delivery_type="pickup", fulfilling_store_id=point.id,
                customer_name=user.name, customer_phone=user.phone, subtotal=5000, final_price=5000, items_count=1)
            session.add_all([stock, order])
            await session.flush()
            session.add(OrderItem(order_id=order.id, product_id=product.id, product_name=product.name,
                product_slug=product.slug, unit="шт", product_type="piece", price=5000, quantity=1,
                total_price=5000, discount_amount=0, final_price=5000))
            active_payment = payment_status in {"pending", "waiting_for_capture", "authorized"}
            payment = Payment(order_id=order.id, amount=5000, status=payment_status if active_payment else "succeeded", provider="yookassa",
                provider_payment_id="audit-captured-" + run,
                refund_status="partial_refunded" if payment_status == "partial_refunded" else None)
            session.add(payment)
            await session.flush()
            if payment_status == "partial_refunded":
                session.add(Refund(payment_id=payment.id, amount=1000, currency="RUB", status="succeeded",
                    provider_refund_id="audit-partial-" + run))
            await session.commit()
        status, login = await call("/auth/login", {"login": user.phone, "password": password})
        assert status == 200
        status, body = await call(f"/{'admin/' if actor == 'admin' else ''}orders/{order.id}/cancel",
            {"reason": "Контроль возврата", **({"notify_customer": False, "release_stock": True} if actor == "admin" else {})},
            login["access_token"])
        allowed = actor == "admin" and not active_payment
        assert status == (200 if allowed else 409), body
        if active_payment:
            assert body["detail"] == "Сначала отмените активный платёж, затем отмените заказ"
        elif actor == "customer":
            assert body["detail"] == "Заказ оплачен, требуется возврат через менеджера"
        async with factory() as session:
            saved = await session.get(Order, order.id)
            saved_payment = await session.get(Payment, payment.id)
            saved_stock = await session.scalar(select(ProductStock).where(ProductStock.product_id == product.id))
            refunds = (await session.scalars(select(Refund).where(Refund.payment_id == payment.id))).all()
            assert saved.status == ("cancelled" if allowed else "confirmed")
            assert saved.payment_status == payment_status
            if not allowed:
                assert saved.cancelled_at is None and saved.cancel_reason is None
            else:
                assert saved.cancelled_at is not None and saved.cancel_reason == "Контроль возврата"
                assert saved_payment.refund_status == "pending"
            assert saved_stock.stock_quantity == (10 if allowed else 9)
            assert saved_stock.reserved_quantity == (0 if allowed else 1)
            assert saved_payment.status == (payment_status if active_payment else "succeeded")
            assert len(refunds) == (1 if payment_status == "partial_refunded" else 0)
    finally:
        if owned:
            async with factory() as session:
                await session.execute(delete(Order).where(Order.user_id == user_id))
                await session.execute(delete(Product).where(Product.id == owned["product"]))
                await session.execute(delete(PickupPoint).where(PickupPoint.id == owned["point"]))
                await session.commit()
