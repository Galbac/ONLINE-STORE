import fnmatch

import pytest

from source.services.order_cache import OrderCacheService


class MemoryRedis:
    def __init__(self):
        self.values = {
            "admin:orders:list:query": "old order list",
            "admin:dashboard:summary": "old dashboard",
            "admin:dashboard:sales:query": "old sales chart",
            "admin:users:list:net-v2:query": "old customer totals",
            "admin:users:detail:net-v2:3": "old customer total",
            "unrelated:settings": "keep",
        }

    async def delete(self, key):
        self.values.pop(key, None)

    async def set(self, key, value, *, ttl_seconds=None):
        self.values[key] = value

    async def delete_by_pattern(self, pattern):
        self.values = {key: value for key, value in self.values.items() if not fnmatch.fnmatchcase(key, pattern)}


@pytest.mark.asyncio
@pytest.mark.parametrize("method", ["invalidate_admin_list", "invalidate_admin_orders"])
async def test_order_changes_drop_related_customer_totals_without_clearing_other_data(method):
    redis = MemoryRedis()
    await getattr(OrderCacheService(), method)(redis_service=redis)
    assert_dashboard_versions(redis)
    assert redis.values == {"unrelated:settings": "keep"}


@pytest.mark.asyncio
@pytest.mark.parametrize("method", ["invalidate_admin_list", "invalidate_admin_orders"])
async def test_order_changes_expire_warmed_promo_usage_counts(method):
    redis = MemoryRedis()
    redis.values.update({
        "admin:promo_codes:list:query": "stale usage count",
        "admin:promo_codes:detail:101": "stale usage count",
    })
    await getattr(OrderCacheService(), method)(redis_service=redis)
    assert_dashboard_versions(redis)
    assert redis.values == {"unrelated:settings": "keep"}


@pytest.mark.asyncio
async def test_payment_order_change_expires_warmed_customer_history_and_dashboard_without_touching_other_accounts():
    redis = MemoryRedis()
    redis.values.update({
        "admin:dashboard:summary": "stale dashboard",
        "admin:dashboard:sales:today": "stale sales",
        "admin:dashboard:low_stock:query": "unchanged stock list",
        "profile:summary:3": "stale active order",
        "profile:orders:3:all": "stale order status",
        "profile:orders:3:pending": "stale filtered counters",
        "orders:my:3:query": "stale my orders",
        "orders:detail:3:101": "stale order details",
        "orders:status:3:101": "stale order tracking",
        "admin:orders:detail:101": "stale admin card",
        "admin:users:3:orders:query": "stale customer history",
        "profile:summary:4": "other account summary",
        "profile:orders:4:query": "other account history",
        "orders:detail:3:102": "another order details",
    })
    await OrderCacheService().invalidate_order(redis_service=redis, user_id=3, order_id=101)
    assert_dashboard_versions(redis)
    version = redis.values.pop('notifications:version:3')
    assert len(version) == 32
    int(version, 16)
    assert redis.values == {
        "unrelated:settings": "keep",
        "admin:dashboard:low_stock:query": "unchanged stock list",
        "profile:summary:4": "other account summary",
        "profile:orders:4:query": "other account history",
        "orders:detail:3:102": "another order details",
    }


def assert_dashboard_versions(redis):
    for section in ['summary', 'sales']:
        version = redis.values.pop(f'admin:dashboard:version:{section}')
        assert len(version) == 32
        int(version, 16)
