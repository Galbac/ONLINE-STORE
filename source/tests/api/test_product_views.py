import os
from datetime import date, timedelta
from uuid import uuid4

import pytest
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from source.db.models.product import Product
from source.repositories.product import ProductRepository
from source.repositories.product_view import ProductViewRepository
from source.schemas.pydantic.admin_product import AdminProductListQueryParams


@pytest.mark.asyncio
async def test_product_view_totals_and_distinct_visitors_in_real_postgres():
    url = os.environ.get("GROCERY_AUDIT_DATABASE_URL")
    if not url:
        pytest.skip("Requires an explicitly selected local grocery_audit database")
    parsed = make_url(url)
    assert parsed.host in {"localhost", "127.0.0.1"} and parsed.database == "grocery_audit"
    engine = create_async_engine(url)
    try:
        async with AsyncSession(engine) as session:
            repo = ProductViewRepository()
            today = date(2026, 12, 21)
            yesterday = today - timedelta(days=1)
            suffix = uuid4().hex
            product = Product(name="Test", slug=uuid4().hex, unit="шт", price=10, article=f"first-{suffix}")
            other = Product(name="Other", slug=uuid4().hex, unit="шт", price=10, article=f"second-{suffix}")
            session.add_all([product, other])
            await session.flush()

            async def totals(start, end):
                stats = await repo.stats(session=session, product_id=product.id, date_from=start, date_to=end)
                return stats.total_views, stats.unique_visitors

            assert await totals(None, today) == (0, 0)
            for _ in range(10):
                assert await repo.track(session=session, product_id=product.id, today=today, visitor_key="u:1")
            assert await totals(today, today) == (10, 1)
            for visitor in ["u:1", "u:2"]:
                assert await repo.track(session=session, product_id=product.id, today=yesterday, visitor_key=visitor)
            assert await repo.track(session=session, product_id=other.id, today=today, visitor_key="u:3")
            assert await totals(yesterday, yesterday) == (2, 2)
            assert await totals(yesterday, today) == (12, 2)
            assert await totals(None, today) == (12, 2)
            products = ProductRepository()
            query = AdminProductListQueryParams(q=suffix, views_from=yesterday, views_to=yesterday, sort="views_desc")
            rows = await products.admin_get_list(session=session, query=query)
            counts = {row.id: row.total_views for row in rows}
            assert counts[product.id] == 2
            assert counts[other.id] == 0
            query.has_views = False
            rows = await products.admin_get_list(session=session, query=query)
            assert [(row.id, row.total_views) for row in rows] == [(other.id, 0)]
            assert await products.admin_count(session=session, query=query) == len(rows)
            query.has_views = True
            query.views_to = today
            query.limit = 1
            assert await products.admin_count(session=session, query=query) == 2
            assert (await products.admin_get_list(session=session, query=query))[0].total_views == 12
            query.page = 2
            assert (await products.admin_get_list(session=session, query=query))[0].id == other.id
            query.sort = "views_asc"
            assert (await products.admin_get_list(session=session, query=query))[0].id == product.id

            product.is_active = False
            await session.flush()
            assert not await repo.track(session=session, product_id=product.id, today=today, visitor_key="u:1")
            assert await totals(None, today) == (12, 2)
            await session.rollback()
    finally:
        await engine.dispose()
