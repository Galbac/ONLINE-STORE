import asyncio
import os
from decimal import Decimal
from uuid import uuid4

import pytest
from sqlalchemy import delete, func, select
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from source.db.models.product import Product
from source.db.models.stock_alert import StockAlert
from source.repositories.stock_alert import StockAlertRepository


@pytest.mark.asyncio
async def test_parallel_subscriptions_create_one_pending_alert_in_real_postgres():
    url = os.environ.get("GROCERY_AUDIT_DATABASE_URL")
    if not url:
        pytest.skip("Requires an explicitly selected local grocery_audit database")
    parsed = make_url(url)
    assert parsed.host in {"localhost", "127.0.0.1"} and parsed.database == "grocery_audit"
    engine = create_async_engine(url)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    product_id = None
    try:
        async with factory() as session:
            product = Product(name="Concurrent alert regression", slug="alert-regression-" + uuid4().hex,
                              unit="шт", price=Decimal(1), stock_quantity=0)
            session.add(product)
            await session.commit()
            product_id = product.id
        async def subscribe():
            async with factory() as session:
                alert = await StockAlertRepository().create_alert(session=session, product_id=product_id, email="regression@example.com")
                await session.commit()
                return alert.id
        ids = await asyncio.gather(*(subscribe() for _ in range(8)))
        assert len(set(ids)) == 1
        async with factory() as session:
            assert await session.scalar(select(func.count()).select_from(StockAlert).where(StockAlert.product_id == product_id)) == 1
    finally:
        if product_id is not None:
            async with factory() as session:
                await session.execute(delete(Product).where(Product.id == product_id))
                await session.commit()
        await engine.dispose()
