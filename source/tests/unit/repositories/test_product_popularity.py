from datetime import datetime
from unittest.mock import AsyncMock, MagicMock

import pytest
from sqlalchemy.dialects import postgresql

from source.db.models.product import Product
from source.repositories.product import ProductRepository
from source.schemas.pydantic.product import ProductPopularQueryParams


@pytest.mark.asyncio
async def test_dashboard_popular_products_include_previews_in_one_query() -> None:
    session = AsyncMock()
    result = MagicMock()
    session.execute.return_value = result
    result.scalars.return_value.all.return_value = [
        Product(id=1, name="Филе", price=399, popularity=10, preview_image_url="/media/chicken.jpg"),
        Product(id=2, name="Фарш", price=185, popularity=9),
    ]

    products = await ProductRepository().get_dashboard_popular_products(session=session)

    session.execute.assert_awaited_once()
    assert [p.preview_image_url for p in products] == ["/media/chicken.jpg", None]


def test_popular_products_rank_recent_valid_orders_for_selected_store() -> None:
    statement = ProductRepository()._popular_statement(
        query=ProductPopularQueryParams(period_days=14, store_id=3),
        category_ids=None,
    )
    compiled = statement.compile(dialect=postgresql.dialect())
    sql = str(compiled)

    assert "count(distinct(order_items.order_id))" in sql
    assert "sum(order_items.quantity)" in sql
    assert "orders.created_date >=" in sql
    assert "orders.status NOT IN" in sql
    assert "coalesce(orders.fulfilling_store_id, orders.pickup_point_id)" in sql
    assert "ORDER BY coalesce(anon_1.order_count" in sql
    assert "products.popularity" not in sql.rsplit("ORDER BY", maxsplit=1)[-1]
    assert 3 in compiled.params.values()
    assert any(isinstance(value, datetime) for value in compiled.params.values())
