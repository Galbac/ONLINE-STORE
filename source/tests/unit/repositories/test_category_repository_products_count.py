from unittest.mock import AsyncMock, MagicMock
from types import SimpleNamespace

from source.errors.category import CategoryCycleError

import pytest

from source.repositories.category import CategoryRepository
from source.repositories.product import ProductRepository
from source.schemas.pydantic.category import CategoryListQueryParams


def test_category_repository_base_statement_filters_available_in_stock() -> None:
    repo = CategoryRepository()
    query = CategoryListQueryParams()
    stmt = repo._base_statement(query=query)
    sql_str = str(stmt)

    assert "products.is_available IS true" in sql_str
    assert "products.stock_quantity >" in sql_str
    assert "products.is_deleted IS false" in sql_str
    assert "products.is_active IS true" in sql_str


@pytest.mark.asyncio
async def test_product_repository_count_active_by_category_id_filters() -> None:
    session = AsyncMock(info={})
    mock_result = MagicMock()
    mock_result.scalar_one.return_value = 7
    session.execute.return_value = mock_result

    repo = ProductRepository()
    count = await repo.count_active_by_category_id(session=session, category_id=102)

    assert count == 7
    assert session.execute.called
    stmt = session.execute.call_args[0][0]
    sql_str = str(stmt)

    assert "products.is_available IS true" in sql_str
    assert "products.stock_quantity >" in sql_str
    assert "products.is_deleted IS false" in sql_str
    assert "products.is_active IS true" in sql_str


@pytest.mark.asyncio
async def test_product_repository_count_active_grouped_by_category_filters() -> None:
    session = AsyncMock(info={})
    mock_result = MagicMock()
    mock_result.all.return_value = [(102, 7)]
    session.execute.return_value = mock_result

    repo = ProductRepository()
    counts = await repo.count_active_grouped_by_category(session=session)

    assert counts == {102: 7}
    assert session.execute.called
    stmt = session.execute.call_args[0][0]
    sql_str = str(stmt)

    assert "products.is_available IS true" in sql_str
    assert "products.stock_quantity >" in sql_str
    assert "products.is_deleted IS false" in sql_str
    assert "products.is_active IS true" in sql_str


@pytest.mark.asyncio
@pytest.mark.parametrize('parents', [{1: 1}, {1: 2, 2: 1}, {1: 2, 2: 3, 3: 1}, {1: 2, 2: 3, 3: 2}])
async def test_public_breadcrumbs_reject_corrupt_cycles_instead_of_looping(parents):

    session = AsyncMock()
    result = MagicMock()
    result.scalars.return_value.all.return_value = [SimpleNamespace(id=id, parent_id=parent, name=str(id), slug=str(id)) for id, parent in parents.items()]
    session.execute.return_value = result
    with pytest.raises(CategoryCycleError):
        await CategoryRepository().get_parent_chain(session=session, category_id=1)


@pytest.mark.asyncio
@pytest.mark.parametrize(('parents', 'start', 'expected'), [({1: None, 2: 1, 3: 2}, 3, [1, 2, 3]), ({1: None}, 1, [1]), ({}, 99, [])])
async def test_public_breadcrumbs_preserve_valid_paths(parents, start, expected):

    session = AsyncMock()
    result = MagicMock()
    result.scalars.return_value.all.return_value = [SimpleNamespace(id=id, parent_id=parent, name=str(id), slug=str(id)) for id, parent in parents.items()]
    session.execute.return_value = result
    response = await CategoryRepository().get_parent_chain(session=session, category_id=start)
    assert [item.id for item in response] == expected
