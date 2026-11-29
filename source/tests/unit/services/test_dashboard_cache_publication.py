import asyncio
from decimal import Decimal

import pytest

from source.services.order_cache import OrderCacheService
from source.services.product_cache import ProductCacheService
from source.tests.unit.services.test_admin_dashboard_service import (
    FakeOrderRepository,
    FakeProductRepository,
    FakeRedisService,
    build_product,
    get_low_stock,
    get_sales,
    get_summary,
)


@pytest.mark.asyncio
@pytest.mark.parametrize('mutation', ['order', 'product'])
async def test_late_summary_reader_cannot_restore_cache_from_before_mutation(mutation):
    captured, release = asyncio.Event(), asyncio.Event()
    redis = FakeRedisService()

    class Repository(FakeOrderRepository):
        async def get_dashboard_stats(self, *, session):
            result = await super().get_dashboard_stats(session=session)
            if not captured.is_set():
                captured.set()
                await release.wait()
            return result

    repository = Repository(new_count=5)
    task = asyncio.create_task(get_summary(redis_service=redis, order_repository=repository))
    try:
        await asyncio.wait_for(captured.wait(), 1)
        repository.new_count = 20
        if mutation == 'order':
            await OrderCacheService().invalidate_admin_list(redis_service=redis)
        else:
            await ProductCacheService().invalidate_all(redis_service=redis)
        release.set()
        assert (await task).orders.new_count == 5
        assert (await get_summary(redis_service=redis, order_repository=repository)).orders.new_count == 20
        assert (await get_summary(redis_service=redis, order_repository=repository)).orders.new_count == 20
    finally:
        release.set()
        await task


@pytest.mark.asyncio
async def test_late_sales_reader_cannot_restore_pre_payment_amount():
    captured, release = asyncio.Event(), asyncio.Event()
    redis = FakeRedisService()

    class Repository(FakeOrderRepository):
        amount = Decimal('100')

        async def get_sales_stats(self, *, session, query):
            result = (await super().get_sales_stats(session=session, query=query)).model_copy(update={'total_amount': self.amount})
            if not captured.is_set():
                captured.set()
                await release.wait()
            return result

    repository = Repository()
    task = asyncio.create_task(get_sales(redis_service=redis, order_repository=repository))
    try:
        await asyncio.wait_for(captured.wait(), 1)
        repository.amount = Decimal('900')
        await OrderCacheService().invalidate_admin_orders(redis_service=redis)
        release.set()
        assert (await task).total_amount == Decimal('100')
        assert (await get_sales(redis_service=redis, order_repository=repository)).total_amount == Decimal('900')
        assert (await get_sales(redis_service=redis, order_repository=repository)).total_amount == Decimal('900')
    finally:
        release.set()
        await task


@pytest.mark.asyncio
async def test_late_stock_reader_cannot_restore_pre_restock_products():
    captured, release = asyncio.Event(), asyncio.Event()
    redis = FakeRedisService()

    class Repository(FakeProductRepository):
        async def get_low_stock(self, *, session, query):
            result = await super().get_low_stock(session=session, query=query)
            if not captured.is_set():
                captured.set()
                await release.wait()
            return result

    product = build_product(product_id=77, name='Restocked product')
    repository = Repository(products=[product])
    task = asyncio.create_task(get_low_stock(redis_service=redis, product_repository=repository))
    try:
        await asyncio.wait_for(captured.wait(), 1)
        product.stock_quantity = Decimal('20')
        await ProductCacheService().invalidate_product(redis_service=redis, product_id=product.id)
        release.set()
        assert len((await task).items) == 1
        for _ in range(2):
            current = await get_low_stock(redis_service=redis, product_repository=repository)
            assert current.items == []
            assert current.total == 0
    finally:
        release.set()
        await task
