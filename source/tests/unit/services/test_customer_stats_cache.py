import fnmatch

import pytest

from source.services.order_cache import OrderCacheService


class MemoryRedis:
    def __init__(self):
        self.values = {
            "admin:orders:list:query": "old order list",
            "admin:users:list:net-v2:query": "old customer totals",
            "admin:users:detail:net-v2:3": "old customer total",
            "unrelated:settings": "keep",
        }

    async def delete_by_pattern(self, pattern):
        self.values = {key: value for key, value in self.values.items() if not fnmatch.fnmatchcase(key, pattern)}


@pytest.mark.asyncio
@pytest.mark.parametrize("method", ["invalidate_admin_list", "invalidate_admin_orders"])
async def test_order_changes_drop_related_customer_totals_without_clearing_other_data(method):
    redis = MemoryRedis()
    await getattr(OrderCacheService(), method)(redis_service=redis)
    assert redis.values == {"unrelated:settings": "keep"}
