import asyncio
import json
import os
from urllib.error import HTTPError
from urllib.parse import urlparse
from urllib.request import Request, urlopen
from uuid import uuid4

import pytest
from sqlalchemy import delete, select, text

from source.db.models.address import Address
from source.db.models.cart import Cart
from source.db.models.delivery_zone import DeliveryZone
from source.db.models.order import Order
from source.db.models.pickup_point import PickupPoint
from source.db.models.product import Product
from source.db.models.product_stock import ProductStock
from source.db.models.user import User
from source.services.auth import AuthService
from source.tests.api.test_profile_address_concurrency import address_database


@pytest.mark.asyncio
@pytest.mark.parametrize("first", ["order", "delete", "order_before_account_deletion"])
async def test_order_and_address_deletion_preserve_active_order_address(address_database, first):
    api = os.environ.get("GROCERY_AUDIT_API_URL")
    if not api:
        pytest.skip("Requires the dedicated local audit API connected to the selected test database")
    parsed = urlparse(api)
    assert parsed.scheme == "http" and parsed.hostname in {"127.0.0.1", "localhost"}
    assert parsed.port in {18009, 18019} and parsed.path in {"", "/"}
    factory, user_id = address_database

    async def call(method, path, body=None, token=None):
        def send():
            request = Request(api.rstrip("/") + "/api" + path, method=method,
                data=json.dumps(body).encode() if body is not None else None,
                headers={"Content-Type": "application/json", **({"Authorization": "Bearer " + token} if token else {})})
            try:
                with urlopen(request, timeout=15) as response:
                    return response.status, json.load(response)
            except HTTPError as error:
                return error.code, json.load(error)
        return await asyncio.to_thread(send)

    run = uuid4().hex
    owned = {}
    tasks = []
    try:
        async with factory() as session:
            user = await session.get(User, user_id)
            password = "AddressOrder" + run + "aA1"
            user.password_hash = AuthService().hash_password(password)
            user.is_phone_verified = True
            point = PickupPoint(name="Address order regression " + run, city=run, address="Контрольная, 1")
            product = Product(name="Address order regression " + run, slug="address-order-" + run,
                unit="шт", price=5000, stock_quantity=10, low_stock_threshold=0)
            session.add_all([point, product])
            await session.flush()
            address = Address(user_id=user_id, city=run, street="Контрольная", house="1", is_default=True)
            zone = DeliveryZone(name="Address order regression " + run, city=run, warehouse_id=point.id,
                price=0, min_order_amount=0)
            session.add_all([address, zone, ProductStock(product_id=product.id, pickup_point_id=point.id,
                stock_quantity=10, price=5000, low_stock_threshold=0)])
            await session.flush()
            owned = {"point": point.id, "product": product.id, "zone": zone.id}
            await session.commit()
        status, login = await call("POST", "/auth/login", {"login": user.phone, "password": password})
        assert status == 200
        token = login["access_token"]
        query = "?store_id=" + str(point.id)
        assert (await call("POST", "/cart/items" + query, {"product_id": product.id, "quantity": 1}, token))[0] == 201
        body = {"delivery_type": "delivery", "payment_method": "on_delivery", "address_id": address.id,
            "customer_name": "Address regression", "customer_phone": user.phone, "expected_cart_total": "5000"}
        if first == "order":
            for snapshot in (
                [{"product_id": product.id + 1, "quantity": "1"}],
                [{"product_id": product.id, "quantity": "2"}],
                [{"product_id": product.id, "quantity": "1"}] * 2,
            ):
                status, conflict = await call("POST", "/orders" + query, {**body, "expected_items": snapshot}, token)
                assert (status, conflict.get("code")) == (409, "CART_ITEMS_CHANGED")
            status, cart = await call("GET", "/cart" + query, token=token)
            assert status == 200 and [item["product_id"] for item in cart["items"]] == [product.id]
            body["expected_items"] = [{"product_id": product.id, "quantity": "1.000"}]
        address_path = "/profile/addresses/" + str(address.id)
        if first == "delete":
            assert (await call("DELETE", address_path, token=token))[0] == 200
            assert (await call("POST", "/orders" + query, body, token))[0] == 404
            status, cart = await call("GET", "/cart" + query, token=token)
            assert status == 200 and len(cart["items"]) == 1
        else:
            async with factory() as gate:
                await gate.execute(select(ProductStock).where(ProductStock.product_id == product.id).with_for_update())
                gate_pid = await gate.scalar(text("SELECT pg_backend_pid()"))
                order_task = asyncio.create_task(call("POST", "/orders" + query, body, token))
                tasks.append(order_task)
                order_pid = None
                for _ in range(150):
                    await gate.execute(text("SELECT pg_stat_clear_snapshot()"))
                    order_pid = await gate.scalar(text("SELECT pid FROM pg_stat_activity WHERE :pid=ANY(pg_blocking_pids(pid)) LIMIT 1"), {"pid": gate_pid})
                    if order_pid is not None or order_task.done():
                        break
                    await asyncio.sleep(0.02)
                assert order_pid is not None, "Order must reach the real PostgreSQL stock lock"
                if first == "order_before_account_deletion":
                    delete_task = asyncio.create_task(
                        call("DELETE", "/users/me", {"password": password, "confirm": True}, token),
                    )
                else:
                    delete_task = asyncio.create_task(call("DELETE", address_path, token=token))
                tasks.append(delete_task)
                delete_waiting = False
                for _ in range(100):
                    await gate.execute(text("SELECT pg_stat_clear_snapshot()"))
                    delete_waiting = bool(await gate.scalar(text("SELECT EXISTS(SELECT 1 FROM pg_stat_activity WHERE :pid=ANY(pg_blocking_pids(pid)))"), {"pid": order_pid}))
                    if delete_waiting or delete_task.done():
                        break
                    await asyncio.sleep(0.02)
                await gate.rollback()
            order_result, delete_result = await asyncio.gather(order_task, delete_task)
            assert delete_waiting, "Deletion must wait until order creation resolves"
            assert order_result[0] == 201 and delete_result[0] == 409
        async with factory() as session:
            stored_address = await session.get(Address, address.id)
            orders = (await session.scalars(select(Order).where(Order.user_id == user_id))).all()
            assert len(orders) == (0 if first == "delete" else 1)
            if orders:
                assert orders[0].delivery_zone_id == zone.id
            assert (await session.get(User, user_id)).is_deleted is False
            assert stored_address.is_deleted is (first == "delete")
            stock = await session.scalar(select(ProductStock).where(ProductStock.product_id == product.id))
            assert stock.stock_quantity == (10 if first == "delete" else 9)
            assert stock.reserved_quantity == (0 if first == "delete" else 1)
    finally:
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        if owned:
            async with factory() as session:
                await session.execute(delete(Order).where(Order.user_id == user_id))
                await session.execute(delete(Cart).where(Cart.user_id == user_id))
                await session.execute(delete(DeliveryZone).where(DeliveryZone.id == owned["zone"]))
                await session.execute(delete(Product).where(Product.id == owned["product"]))
                await session.execute(delete(PickupPoint).where(PickupPoint.id == owned["point"]))
                await session.commit()
