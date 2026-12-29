from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from pydantic import ValidationError
from sqlalchemy.dialects import postgresql

from source.repositories.favorite import FavoriteRepository
from source.schemas.pydantic.favorite import FavoritesQueryParams
from source.services.favorite import FavoriteService
from source.services.favorite_cache import FavoriteCacheService
from source.tests.unit.services.test_favorite_service import FakeRedisService, FakeUser, build_product


@pytest.mark.asyncio
async def test_index_is_scoped_cached_and_separate_from_product_cards():
    redis = FakeRedisService()
    repository = FavoriteRepository()
    repository.get_by_user_id = AsyncMock(return_value=[build_product(1).response])
    prices = Mock()
    prices.all.return_value = []
    session = SimpleNamespace(info={}, execute=AsyncMock(side_effect=[[(1, "Яблоко"), (2, "Мёд")], prices, [], prices, []]))
    args = dict(session=session, redis_service=redis, favorite_cache_service=FavoriteCacheService(),
                favorite_repository=repository, user=FakeUser(), query=FavoritesQueryParams(limit=1, include_index=True))
    first = await FavoriteService().get_favorites(**args)
    assert [item.id for item in first.items] == [1]
    assert [item.model_dump() for item in first.index] == [{"id": 1, "name": "Яблоко"}, {"id": 2, "name": "Мёд"}]
    assert first.total == first.pages == 2
    assert first == await FavoriteService().get_favorites(**args)
    assert session.execute.await_count == 5  # Один индекс, цены и галереи для обоих запросов.
    repository.get_by_user_id.assert_awaited_once()


@pytest.mark.asyncio
async def test_index_and_batch_filter_user_and_store_and_have_stable_order():
    session = SimpleNamespace(info={"store_id": 41}, execute=AsyncMock(return_value=[]))
    repository = FavoriteRepository()
    await repository.get_index(session=session, user_id=7)
    result = Mock()
    result.all.return_value = []
    session.execute.return_value = result
    await repository.get_by_user_id(session=session, user_id=7, query=FavoritesQueryParams(product_ids=[8, 9]))
    assert session.execute.await_count == 2
    for call in session.execute.await_args_list:
        sql = call.args[0].compile(dialect=postgresql.dialect())
        assert "favorites.user_id =" in str(sql) and "favorites.store_id =" in str(sql)
        assert 7 in sql.params.values() and 41 in sql.params.values()
        assert "favorites.created_date DESC, favorites.id DESC" in str(sql)
    assert [8, 9] in sql.params.values()


@pytest.mark.parametrize("params", [
    {"product_ids": []}, {"product_ids": [0]}, {"product_ids": [1, 2], "limit": 1},
    {"product_ids": [1], "page": 2}, {"product_ids": [1], "include_index": True},
])
def test_invalid_batches_are_rejected(params):
    with pytest.raises(ValidationError):
        FavoritesQueryParams(**params)


@pytest.mark.asyncio
async def test_requested_cards_return_only_found_favorites_without_cached_pages():
    session = SimpleNamespace(info={})
    repository = AsyncMock()
    repository.get_by_user_id.return_value = [build_product(9).response]
    redis = FakeRedisService()
    page = await FavoriteService().get_favorites(
        session=session, redis_service=redis, favorite_cache_service=FavoriteCacheService(),
        favorite_repository=repository, user=FakeUser(), query=FavoritesQueryParams(product_ids=[8, 9]),
    )
    assert page.index is None
    assert page.total == 1
    assert [card.id for card in page.items] == [9]
    assert not redis.values
    repository.get_by_user_id.assert_awaited_once()
    repository.get_index.assert_not_awaited()
