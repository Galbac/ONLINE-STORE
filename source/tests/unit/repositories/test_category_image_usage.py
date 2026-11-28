import pytest
from sqlalchemy import create_engine, text

from source.repositories.category import CategoryRepository


@pytest.mark.asyncio
@pytest.mark.parametrize('links', [0, 1, 2, 50])
async def test_image_usage_accepts_multiple_category_references(links):
    engine = create_engine('sqlite:///:memory:')
    try:
        with engine.begin() as connection:
            connection.execute(text('CREATE TABLE categories (id INTEGER PRIMARY KEY, image_file_id INTEGER)'))
            connection.execute(text('INSERT INTO categories (id, image_file_id) VALUES (1000, 777)'))
            for index in range(links):
                connection.execute(text('INSERT INTO categories (id, image_file_id) VALUES (:id, 42)'), {'id': index + 1})

            class AsyncConnection:
                async def execute(self, statement):
                    return connection.execute(statement)

            assert await CategoryRepository().exists_by_image_file_id(session=AsyncConnection(), file_id=42) is bool(links)
    finally:
        engine.dispose()
