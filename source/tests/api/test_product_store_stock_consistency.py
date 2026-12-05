from uuid import uuid4
import asyncio

import pytest
from sqlalchemy import delete, select

from source.db.models.pickup_point import PickupPoint
from source.db.models.product import Product
from source.db.models.product_stock import ProductStock
from source.tests.api.test_profile_address_concurrency import address_database
from source.tests.api.test_staff_operation_boundaries import staff_api
from source.tests.api.test_telegram_notification_channels import call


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
