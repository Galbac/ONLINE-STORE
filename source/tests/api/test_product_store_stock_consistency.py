from uuid import uuid4
import asyncio
import os
from decimal import Decimal

import pytest
from sqlalchemy import delete, select

from source.db.models.pickup_point import PickupPoint
from source.db.models.product import Product
from source.db.models.product_stock import ProductStock
from source.tests.api.test_profile_address_concurrency import address_database
from source.tests.api.test_staff_operation_boundaries import staff_api
from source.tests.api.test_telegram_notification_channels import call


@pytest.mark.asyncio
async def test_store_import_keeps_available_and_reserved_stock_separate(address_database, staff_api):
    token = os.environ.get("GROCERY_AUDIT_ONE_C_TOKEN")
    if not token:
        pytest.skip("Requires the local 1C integration token")
    factory, _ = address_database
    api, admin = staff_api
    key = uuid4().hex
    point = PickupPoint(name="Импорт " + key, external_1c_id="store-" + key, sort_order=9999)
    product = Product(name="Импорт " + key, slug="import-" + key, external_1c_id=key, price=100, unit="шт")
    async with factory() as session:
        session.add_all([point, product])
        await session.commit()
    try:
        item = {"product_external_1c_id": key, "warehouse_external_1c_id": point.external_1c_id}
        status, result = await call(api, "/api/integration/1c/prices", "POST",
                                    {"items": [dict(item, price="129.90", currency="RUB")]}, token)
        assert status == 200 and result["updated"] == 1
        for available, fields, reserved in [(37, {"reserved_quantity": 3}, 3), (25, {}, 3), (25, {"reserved_quantity": 0}, 0)]:
            status, result = await call(api, "/api/integration/1c/stocks", "POST",
                                        {"items": [dict(item, stock_quantity=available, **fields)]}, token)
            assert status == 200 and result["updated"] == 1 and not result["errors"]
            status, stores = await call(api, f"/api/admin/products/{product.id}/stores", token=admin)
            assert status == 200
            store = next(row for row in stores if row["store_id"] == point.id)
            assert Decimal(store["reserved_quantity"]) == reserved
            assert Decimal(store["stock_quantity"]) == available
            status, detail = await call(api, f"/api/products/{product.id}?store_id={point.id}")
            assert status == 200 and Decimal(detail["stock_quantity"]) == available
            assert Decimal(detail["price"]) == Decimal("129.90")
            async with factory() as session:
                aggregate = await session.get(Product, product.id)
                assert aggregate.stock_quantity == available and aggregate.reserved_quantity == reserved
    finally:
        async with factory() as session:
            await session.execute(delete(Product).where(Product.id == product.id))
            await session.execute(delete(PickupPoint).where(PickupPoint.id == point.id))
            await session.commit()


@pytest.mark.asyncio
@pytest.mark.parametrize("endpoint", ["", "/stock"])
async def test_global_stock_write_cannot_diverge_from_existing_store_stocks(address_database, staff_api, endpoint):
    factory, _ = address_database
    api, admin = staff_api
    product_id = None
    try:
        async with factory() as session:
            point_id = await session.scalar(select(PickupPoint.id).where(PickupPoint.is_active.is_(True)).limit(1))
            assert point_id is not None
            product = Product(name="Audit store aggregate consistency", slug="audit-aggregate-" + uuid4().hex,
                price=100, unit="шт", stock_quantity=7)
            session.add(product)
            await session.flush()
            product_id = product.id
            session.add(ProductStock(product_id=product_id, pickup_point_id=point_id, stock_quantity=7))
            await session.commit()
        status, response = await call(api, f"/api/admin/products/{product_id}" + endpoint, "PATCH", {"stock_quantity": 3}, admin)
        assert status == 400 and "магазин" in response["detail"].lower(), response
        async with factory() as session:
            product = await session.get(Product, product_id)
            stock = await session.scalar(select(ProductStock).where(ProductStock.product_id == product_id))
            assert product.stock_quantity == stock.stock_quantity == 7
    finally:
        if product_id is not None:
            async with factory() as session:
                await session.execute(delete(ProductStock).where(ProductStock.product_id == product_id))
                await session.execute(delete(Product).where(Product.id == product_id))
                await session.commit()


@pytest.mark.asyncio
@pytest.mark.parametrize("endpoint", ["", "/stock"])
@pytest.mark.parametrize("attempt", range(3))
async def test_first_store_assignment_and_legacy_stock_write_are_serialized(address_database, staff_api, endpoint, attempt):
    factory, _ = address_database
    api, admin = staff_api
    product_id = None
    try:
        async with factory() as session:
            point_id = await session.scalar(select(PickupPoint.id).where(PickupPoint.is_active.is_(True)).limit(1))
            assert point_id is not None
            product = Product(name="Audit concurrent store assignment", slug="audit-aggregate-race-" + uuid4().hex,
                price=100, unit="шт", stock_quantity=0)
            session.add(product)
            await session.commit()
            product_id = product.id
        global_result, branch_result = await asyncio.gather(
            call(api, f"/api/admin/products/{product_id}" + endpoint, "PATCH", {"stock_quantity": 3}, admin),
            call(api, f"/api/admin/products/{product_id}/stores/{point_id}", "PATCH", {"stock_quantity": 7}, admin),
        )
        assert global_result[0] in {200, 400}, global_result
        assert branch_result[0] == 200, branch_result
        async with factory() as session:
            product = await session.get(Product, product_id)
            stock = await session.scalar(select(ProductStock).where(ProductStock.product_id == product_id))
            assert product.stock_quantity == stock.stock_quantity == 7
    finally:
        if product_id is not None:
            async with factory() as session:
                await session.execute(delete(ProductStock).where(ProductStock.product_id == product_id))
                await session.execute(delete(Product).where(Product.id == product_id))
                await session.commit()


@pytest.mark.asyncio
async def test_bulk_store_upserts_preserve_reservations(address_database):
    from datetime import UTC, datetime
    from source.repositories.product_stock import ProductStockRepository

    factory, _ = address_database
    async with factory() as session:
        repo = ProductStockRepository()
        point = PickupPoint(name="Импорт", external_1c_id=uuid4().hex)
        products = [Product(name="Импорт", slug=uuid4().hex, price=100, unit="шт") for _ in range(3)]
        session.add_all([point, *products])
        await session.flush()
        now = datetime.now(UTC)
        keys = [{"product_id": p.id, "pickup_point_id": point.id} for p in products]
        await repo.import_prices(session=session, rows=[
            dict(key, price=99, old_price=100, price_updated_at=now) for key in keys
        ])
        await repo.import_prices(session=session, rows=[
            dict(key, price=98, old_price=None, price_updated_at=now) for key in keys
        ])
        for fields, expected in [({"reserved_quantity": 2}, 2), ({}, 2), ({"reserved_quantity": 0}, 0)]:
            totals = await repo.import_stocks(session=session, rows=[
                dict(key, stock_quantity=5, stock_updated_at=now, **fields) for key in keys
            ])
            assert totals == {p.id: (5, expected) for p in products}
        stocks = await repo.get_for_import(session=session, keys={(p.id, point.id) for p in products})
        assert len(stocks) == 3
        assert all(s.price == 98 and s.old_price is None for s in stocks.values())
