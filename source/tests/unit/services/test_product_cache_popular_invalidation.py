from fnmatch import fnmatch
from types import SimpleNamespace

import pytest

from source.services.product_cache import ProductCacheService


class RecordingRedis:
    def __init__(self) -> None:
        self.deleted_patterns: list[str] = []
        self.values: dict[str, str] = {}

    async def set(self, key: str, value: str, *, ttl_seconds: int | None = None) -> None:
        self.values[key] = value

    async def delete_by_pattern(self, pattern: str) -> None:
        self.deleted_patterns.append(pattern)
        for key in list(self.values):
            if fnmatch(key, pattern):
                self.values.pop(key)

    async def delete(self, key: str) -> None:
        self.values.pop(key, None)


@pytest.mark.asyncio
async def test_stock_changes_invalidate_popular_product_cache() -> None:
    redis = RecordingRedis()

    await ProductCacheService().invalidate_by_stock_changes(
        redis_service=redis,
        products=[SimpleNamespace(id=12, slug="milk")],
    )

    assert "products:popular:*" in redis.deleted_patterns


@pytest.mark.asyncio
@pytest.mark.parametrize("scope", ["product", "all"])
async def test_product_changes_remove_warmed_inventory_dashboard_caches(scope: str) -> None:
    redis = RecordingRedis()
    redis.values = {
        "admin:dashboard:summary": "old active-product and low-stock counts",
        "admin:dashboard:low_stock:page1": "old stock list",
        "admin:dashboard:low_stock:category11": "old filtered stock list",
        "favorites:42:store4": "old product name and price",
        "favorites:43:store4": "another customer product card",
        "cart:42:4": "old cart item price",
        "cart:summary:42:4": "old total",
        "admin:dashboard:sales:month": "unaffected sales",
        "profile:addresses:42": "unaffected customer addresses",
    }
    service = ProductCacheService()
    if scope == "product":
        await service.invalidate_product(redis_service=redis, product_id=12, slug="milk")
    else:
        await service.invalidate_all(redis_service=redis)

    for section in ['summary', 'low_stock']:
        version = redis.values.pop(f'admin:dashboard:version:{section}')
        assert len(version) == 32
        int(version, 16)
    assert redis.values == {
        "admin:dashboard:sales:month": "unaffected sales",
        "profile:addresses:42": "unaffected customer addresses",
    }


@pytest.mark.asyncio
async def test_batch_product_invalidation_scans_once_for_details_and_retains_other_products():
    from unittest.mock import AsyncMock
    from source.services.redis import RedisService

    class Client:
        delete = AsyncMock()

        async def scan_iter(self, **kwargs):
            assert kwargs["match"] == "products:*"
            for key in (b"products:detail:1:abc", "products:detail:10:def", "products:slug:tea:x", "products:slug:teapot:x"):
                yield key

    client = Client()
    await RedisService(client).delete_product_details(ids={1, 2}, slugs={"tea"})
    client.delete.assert_awaited_once_with(b"products:detail:1:abc", "products:slug:tea:x")


@pytest.mark.asyncio
@pytest.mark.parametrize("scope", ["all", "product"])
async def test_product_details_expire_before_unrelated_lists_on_stock_updates(scope: str) -> None:
    redis = RecordingRedis()
    service = ProductCacheService()
    if scope == "all":
        await service.invalidate_all(redis_service=redis)
        expected = {"products:detail:*", "products:slug:*"}
    else:
        await service.invalidate_product(redis_service=redis, product_id=5, slug="milk")
        expected = {"products:detail:5:*", "products:slug:milk:*"}

    assert set(redis.deleted_patterns[:2]) == expected
    assert "products:list:*" in redis.deleted_patterns
