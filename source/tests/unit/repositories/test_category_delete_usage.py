import pytest
from sqlalchemy import create_engine, text

from source.repositories.category import CategoryRepository
from source.repositories.product import ProductRepository


@pytest.mark.asyncio
@pytest.mark.parametrize('kind', ['children', 'products'])
@pytest.mark.parametrize('links', [0, 1, 2, 50])
async def test_category_delete_guards_accept_multiple_active_references(kind, links):
    engine = create_engine('sqlite:///:memory:')
    table = 'categories' if kind == 'children' else 'products'
    reference = 'parent_id' if kind == 'children' else 'category_id'
    try:
        with engine.begin() as connection:
            connection.execute(text(f'CREATE TABLE {table} (id INTEGER PRIMARY KEY, {reference} INTEGER, is_active BOOLEAN, is_deleted BOOLEAN)'))
            connection.execute(text(f'INSERT INTO {table} VALUES (1000, 42, 0, 0), (1001, 42, 1, 1), (1002, 777, 1, 0)'))
            for index in range(links):
                connection.execute(text(f'INSERT INTO {table} VALUES (:id, 42, 1, 0)'), {'id': index + 1})

            class AsyncConnection:
                async def execute(self, statement):
                    return connection.execute(statement)

            session = AsyncConnection()
            if kind == 'children':
                result = await CategoryRepository().has_active_children(session=session, parent_id=42)
            else:
                result = await ProductRepository().exists_by_category_id(session=session, category_id=42)
            assert result is bool(links)
    finally:
        engine.dispose()
