import asyncio
import os
from decimal import Decimal
from urllib.parse import urlparse
from uuid import uuid4

import pytest
from sqlalchemy import delete, select

from source.db.models.loyalty import LoyaltyAccount, LoyaltyTransaction
from source.db.models.notification import Notification
from source.db.models.order import Order
from source.db.models.order_status_history import OrderStatusHistory
from source.db.models.store_settings import StoreSettings
from source.tests.api.test_profile_address_concurrency import address_database
from source.tests.api.test_staff_operation_boundaries import send, staff_api
from source.db.models.pickup_point import PickupPoint
from source.db.models.product import Product
from source.db.models.product_stock import ProductStock
from source.db.models.user import User
from source.db.models.cart import Cart
from source.services.auth import AuthService
from source.tests.api.test_telegram_notification_channels import call


@pytest.mark.asyncio
async def test_checkout_reconfirms_changed_points_and_keeps_order_breakdown(address_database, staff_api):
    factory, owner_id = address_database
    api, admin = staff_api
    password = "AuditLoyalty" + uuid4().hex + "aA1"
    async with factory() as session:
        owner = await session.get(User, owner_id)
        owner.password_hash = AuthService().hash_password(password)
        owner.is_phone_verified = True
        point_id = await session.scalar(select(PickupPoint.id).where(
            PickupPoint.is_active.is_(True), PickupPoint.is_deleted.is_(False),
        ).order_by(PickupPoint.id).limit(1))
        product = Product(name="Audit loyalty grams", slug="audit-loyalty-" + uuid4().hex, price=12500,
                          unit="кг", product_type="weight", stock_quantity=10, min_quantity="0.025", quantity_step="0.025")
        session.add_all([
            product, LoyaltyAccount(user_id=owner_id, balance=23),
            LoyaltyTransaction(user_id=owner_id, amount=23, transaction_type="accrual", description="Opening balance"),
        ])
        await session.flush()
        session.add(ProductStock(product_id=product.id, pickup_point_id=point_id, stock_quantity=10, price=12500))
        await session.commit()
    try:
        status, auth = await call(api, "/api/auth/login", "POST", {"login": owner.phone, "password": password})
        assert status == 200
        token = auth["access_token"]
        status, cart = await call(api, f"/api/cart/items?store_id={point_id}", "POST",
                                  {"product_id": product.id, "quantity": "0.125"}, token)
        assert status == 201, cart
        path = f"/api/orders?store_id={point_id}"
        payload = {
            "delivery_type": "pickup", "pickup_point_id": point_id, "payment_method": "on_delivery",
            "customer_name": owner.name, "customer_phone": owner.phone, "expected_cart_total": "1562.50",
        }
        status, changed = await call(api, path, "POST", {**payload, "use_points": 87}, token)
        assert status == 409 and changed["code"] == "LOYALTY_BALANCE_CHANGED" and changed["available_points"] == 23
        async with factory() as session:
            assert await session.scalar(select(Order.id).where(Order.user_id == owner_id)) is None
            assert await session.scalar(select(LoyaltyAccount.balance).where(LoyaltyAccount.user_id == owner_id)) == 23
            assert await session.scalar(select(ProductStock.stock_quantity).where(ProductStock.product_id == product.id)) == 10
        status, created = await call(api, path, "POST", {**payload, "use_points": 23}, token)
        assert status == 201 and created["points_spent"] == 23
        order_id = created["id"]
        for url, key in [
            (f"/api/orders/{order_id}", token), (f"/api/admin/orders/{order_id}", admin),
            (f"/api/admin/orders/{order_id}/print?format=json", admin),
        ]:
            status, data = await call(api, url, token=key)
            assert status == 200 and data["points_spent"] == 23
            assert Decimal(data["items"][0]["quantity"]) == Decimal("0.125")
            assert Decimal(data["subtotal"]) == Decimal("1562.50")
            assert Decimal(data["final_price"]) == Decimal("1539.50")
        assert (await call(api, f"/api/orders/{order_id}/cancel", "POST", {"reason": "Audit"}, token))[0] == 200
        for direction, page, total, kind, amount in [
            ("credit", 1, 2, "refund", 23),
            ("credit", 2, 2, "accrual", 23),
            ("debit", 1, 1, "write_off", -23),
            ("all", 2, 3, "write_off", -23),
        ]:
            path = f"/api/profile/loyalty?direction={direction}&page={page}&limit=1"
            status, history = await call(api, path, token=token)
            assert status == 200 and history["balance"] == 23
            assert history["total"] == history["pages"] == total
            item, = history["transactions"]
            assert item["transaction_type"] == kind and item["amount"] == amount
            assert item["order_id"] == (None if kind == "accrual" else order_id)
            if kind in {"write_off", "refund"}:
                assert item["description"].endswith(f"#{created['order_number']}")
        async with factory() as session:
            amounts = await session.scalars(select(LoyaltyTransaction.amount).where(LoyaltyTransaction.order_id == order_id))
            assert sorted(amounts.all()) == [-23, 23]
            assert await session.scalar(select(LoyaltyAccount.balance).where(LoyaltyAccount.user_id == owner_id)) == 23
            assert await session.scalar(select(ProductStock.stock_quantity).where(ProductStock.product_id == product.id)) == 10
        for stored, shown in [
            (f"Списание бонусов на заказ #{order_id}", f"Списание бонусов на заказ #{created['order_number']}"),
            ("Корректировка по обращению", "Корректировка по обращению"),
        ]:
            async with factory() as session:
                debit = await session.scalar(select(LoyaltyTransaction).where(
                    LoyaltyTransaction.order_id == order_id, LoyaltyTransaction.transaction_type == "write_off",
                ))
                debit.description = stored
                await session.commit()
            status, history = await call(api, "/api/profile/loyalty?direction=debit", token=token)
            assert status == 200 and history["transactions"][0]["description"] == shown
            async with factory() as session:
                assert await session.scalar(select(LoyaltyTransaction.description).where(
                    LoyaltyTransaction.order_id == order_id, LoyaltyTransaction.transaction_type == "write_off",
                )) == stored
    finally:
        async with factory() as session:
            await session.execute(delete(Order).where(Order.user_id == owner_id))
            await session.execute(delete(Cart).where(Cart.user_id == owner_id))
            await session.execute(delete(ProductStock).where(ProductStock.product_id == product.id))
            await session.execute(delete(Product).where(Product.id == product.id))
            await session.commit()


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["courier", "admin_status"])
async def test_disabled_loyalty_program_does_not_accrue_cashback_on_delivery(address_database, operation):
    api = os.environ.get("GROCERY_AUDIT_API_URL")
    if not api:
        pytest.skip("Requires the dedicated local audit API")
    parsed = urlparse(api)
    assert parsed.scheme == "http" and parsed.hostname in {"127.0.0.1", "localhost"}
    assert parsed.port in {18009, 18019} and parsed.path in {"", "/"}
    factory, owner_id = address_database
    original_enabled = None
    order_id = None
    try:
        async with factory() as session:
            settings = await session.scalar(select(StoreSettings).order_by(StoreSettings.id).limit(1))
            original_enabled = settings.loyalty_program_enabled
            settings.loyalty_program_enabled = False
            order = Order(user_id=owner_id, order_number="LOYALTY-OFF-" + uuid4().hex,
                status="delivering", payment_method="on_delivery", payment_status="unpaid",
                delivery_type="delivery", customer_name="Loyalty switch audit", customer_phone="+79990000003",
                subtotal=1000, final_price=1000, items_count=0)
            session.add(order)
            await session.commit()

            order_id = order.id
        status, login = await asyncio.to_thread(send, api, "/api/auth/login", "unused-test-token",
            {"login": "+79990000001", "password": "StrongPassword123"})
        assert status == 200
        path = f"/api/admin/orders/{order_id}/" + ("mark-delivered" if operation == "courier" else "status")
        status, response = await asyncio.to_thread(send, api, path, login["access_token"],
            {} if operation == "courier" else {"status": "delivered", "notify_customer": False},
            method="POST" if operation == "courier" else "PATCH")
        assert status == 200, response
        async with factory() as session:
            transactions = (await session.scalars(select(LoyaltyTransaction).where(
                LoyaltyTransaction.order_id == order_id,
            ))).all()
            assert transactions == [], "Disabled program must not award cashback"
            stored = await session.get(Order, order_id)
            assert stored.status == "delivered" and stored.payment_status == "paid"
    finally:
        async with factory() as session:
            if original_enabled is not None:
                settings = await session.scalar(select(StoreSettings).order_by(StoreSettings.id).limit(1))
                settings.loyalty_program_enabled = original_enabled
            if order_id is not None:
                await session.execute(delete(LoyaltyTransaction).where(LoyaltyTransaction.order_id == order_id))
                await session.execute(delete(OrderStatusHistory).where(OrderStatusHistory.order_id == order_id))
                await session.execute(delete(Notification).where(Notification.user_id == owner_id))
                await session.execute(delete(Order).where(Order.id == order_id))
            await session.commit()


@pytest.mark.asyncio
async def test_disabled_loyalty_reports_zero_cashback_and_rejects_spending_without_side_effects(address_database):
    api = os.environ.get("GROCERY_AUDIT_API_URL")
    if not api:
        pytest.skip("Requires dedicated local API")
    parsed = urlparse(api)
    assert parsed.hostname in {"127.0.0.1", "localhost"} and parsed.port in {18009, 18019}
    factory, owner_id = address_database
    original_enabled = None
    product_id = None
    try:
        async with factory() as session:
            settings = await session.scalar(select(StoreSettings).order_by(StoreSettings.id).limit(1))
            original_enabled = settings.loyalty_program_enabled
            settings.loyalty_program_enabled = False
            owner = await session.get(User, owner_id)
            password = "AuditLoyalty" + uuid4().hex + "aA1"
            owner.password_hash = AuthService().hash_password(password)
            owner.is_phone_verified = True
            session.add(LoyaltyAccount(user_id=owner_id, balance=100))
            session.add(LoyaltyTransaction(user_id=owner_id, amount=100, transaction_type="accrual", description="Audit initial balance"))
            point_id = await session.scalar(select(PickupPoint.id).where(PickupPoint.is_active.is_(True)).order_by(PickupPoint.id).limit(1))
            assert point_id is not None
            product = Product(name="Audit loyalty spending", slug="audit-loyalty-" + uuid4().hex,
                price=5000, unit="шт", stock_quantity=10)
            session.add(product)
            await session.flush()
            product_id = product.id
            session.add(ProductStock(product_id=product_id, pickup_point_id=point_id, stock_quantity=10, price=5000))
            await session.commit()
        status, auth = await call(api, "/api/auth/login", "POST", {"login": owner.phone, "password": password})
        assert status == 200
        token = auth["access_token"]
        status, info = await call(api, "/api/profile/loyalty", token=token)
        assert status == 200 and info["cashback_percent"] == 0 and info["balance"] == 100
        assert [item["amount"] for item in info["transactions"]] == [100]
        status, history = await call(api, "/api/profile/loyalty?direction=debit", token=token)
        assert status == 200 and history["total"] == history["pages"] == 0
        assert history["transactions"] == [] and history["balance"] == 100
        assert (await call(api, "/api/profile/loyalty?direction=unknown", token=token))[0] == 400
        assert (await call(api, f"/api/cart/items?store_id={point_id}", "POST", {"product_id": product_id, "quantity": 1}, token))[0] == 201
        status, response = await call(api, f"/api/orders?store_id={point_id}", "POST", {
            "delivery_type": "pickup", "pickup_point_id": point_id, "payment_method": "on_delivery",
            "customer_name": owner.name, "customer_phone": owner.phone, "use_points": 50,
        }, token)
        assert status == 409 and "Бонусная программа временно отключена" in response["detail"]
        async with factory() as session:
            assert await session.scalar(select(Order.id).where(Order.user_id == owner_id)) is None
            assert await session.scalar(select(LoyaltyAccount.balance).where(LoyaltyAccount.user_id == owner_id)) == 100
            stock = await session.scalar(select(ProductStock).where(ProductStock.product_id == product_id))
            assert stock.stock_quantity == 10 and stock.reserved_quantity == 0
            assert len((await session.scalars(select(LoyaltyTransaction).where(LoyaltyTransaction.user_id == owner_id))).all()) == 1
    finally:
        async with factory() as session:
            if original_enabled is not None:
                settings = await session.scalar(select(StoreSettings).order_by(StoreSettings.id).limit(1))
                settings.loyalty_program_enabled = original_enabled
            if product_id is not None:
                await session.execute(delete(Cart).where(Cart.user_id == owner_id))
                await session.execute(delete(ProductStock).where(ProductStock.product_id == product_id))
                await session.execute(delete(Product).where(Product.id == product_id))
            await session.commit()
