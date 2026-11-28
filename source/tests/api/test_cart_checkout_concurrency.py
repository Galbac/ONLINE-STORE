import asyncio
import os
from decimal import Decimal
from uuid import uuid4

import pytest
import pytest_asyncio
from sqlalchemy import delete
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from source.db.models.cart import Cart
from source.db.models.cart_item import CartItem
from source.db.models.product import Product
from source.db.models.user import User
from source.repositories.cart import CartRepository
from source.repositories.cart_item import CartItemRepository


@pytest_asyncio.fixture
async def cart_database():
    url = os.environ.get("GROCERY_AUDIT_DATABASE_URL")
    if not url:
        pytest.skip("Requires an explicitly selected local grocery_audit database")
    parsed = make_url(url)
    assert parsed.host in {"localhost", "127.0.0.1"} and parsed.database == "grocery_audit"
    engine = create_async_engine(url)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    user_id = product_id = None
    try:
        async with factory() as session:
            user = User(name="Cart concurrency regression", phone="+7999" + str(uuid4().int % 10**7).zfill(7), password_hash="audit-unused-password")
            product = Product(name="Cart concurrency regression", slug="cart-regression-" + uuid4().hex, unit="шт", price=Decimal("1"), stock_quantity=1)
            session.add_all([user, product])
            await session.flush()
            user_id, product_id = user.id, product.id
            cart = Cart(user_id=user_id)
            session.add(cart)
            await session.flush()
            session.add(CartItem(cart_id=cart.id, product_id=product_id, name=product.name, quantity=Decimal("1"), unit="шт", price=Decimal("1"), total_price=Decimal("1")))
            await session.commit()
        yield factory, user_id, cart.id, product_id
    finally:
        async with factory() as session:
            if user_id is not None:
                await session.execute(delete(User).where(User.id == user_id))
            if product_id is not None:
                await session.execute(delete(Product).where(Product.id == product_id))
            await session.commit()
        await engine.dispose()


@pytest.mark.asyncio
async def test_parallel_checkout_consumes_the_cart_once_in_real_postgres(cart_database):
    factory, user_id, _, _ = cart_database
    start = asyncio.Event()

    async def consume():
        async with factory() as session:
            await start.wait()
            cart = await CartRepository().get_by_user_id(session=session, user_id=user_id, for_update=True)
            items = await CartItemRepository().get_by_cart_id(session=session, cart_id=cart.id)
            await asyncio.sleep(0.05)
            await CartItemRepository().delete_by_cart_id(session=session, cart_id=cart.id)
            await session.commit()
            return len(items)

    tasks = [asyncio.create_task(consume()) for _ in range(2)]
    start.set()
    assert sorted(await asyncio.gather(*tasks)) == [0, 1]


@pytest.mark.asyncio
async def test_waiting_checkout_reloads_items_preloaded_before_the_cart_lock(cart_database):
    factory, user_id, cart_id, _ = cart_database
    preloaded = asyncio.Event()

    async def checkout():
        async with factory() as session:
            old_items = await CartItemRepository().get_by_cart_id(session=session, cart_id=cart_id)
            assert old_items[0].quantity == Decimal("1")
            preloaded.set()
            await CartRepository().get_by_user_id(session=session, user_id=user_id, for_update=True)
            fresh_items = await CartItemRepository().get_by_cart_id(session=session, cart_id=cart_id)
            return fresh_items[0].quantity

    async with factory() as writer:
        await CartRepository().get_by_user_id(session=writer, user_id=user_id, for_update=True)
        items = await CartItemRepository().get_by_cart_id(session=writer, cart_id=cart_id)
        items[0].quantity = Decimal("2")
        items[0].total_price = Decimal("2")
        await writer.flush()
        task = asyncio.create_task(checkout())
        await asyncio.wait_for(preloaded.wait(), timeout=5)
        await writer.commit()
        assert await asyncio.wait_for(task, timeout=5) == Decimal("2")


@pytest.mark.asyncio
@pytest.mark.parametrize("initial_quantity", [0, 1])
async def test_parallel_additions_create_one_line_without_losing_quantity(cart_database, initial_quantity):
    factory, user_id, cart_id, product_id = cart_database
    if initial_quantity == 0:
        async with factory() as session:
            await CartItemRepository().delete_by_cart_id(session=session, cart_id=cart_id)
            await session.commit()
    start = asyncio.Event()

    async def add():
        async with factory() as session:
            await start.wait()
            cart = await CartRepository().get_or_create_by_user_id(session=session, user_id=user_id)
            product = await session.get(Product, product_id)
            await asyncio.sleep(0.05)
            await CartItemRepository().create_or_update(session=session, cart_id=cart.id, product=product, quantity=Decimal("1"))
            await session.commit()

    tasks = [asyncio.create_task(add()) for _ in range(2)]
    start.set()
    await asyncio.gather(*tasks)
    async with factory() as session:
        items = await CartItemRepository().get_by_cart_id(session=session, cart_id=cart_id)
        assert len(items) == 1
        assert items[0].quantity == Decimal(initial_quantity + 2)


@pytest.mark.asyncio
@pytest.mark.parametrize("summary", [False, True])
async def test_cart_cache_miss_waits_for_pending_mutation_before_caching(cart_database, summary):
    from types import SimpleNamespace
    from source.repositories.product import ProductRepository
    from source.repositories.promo_code import PromoCodeRepository
    from source.services.cart import CartCalculatorService, CartService
    from source.services.cart_cache import CartCacheService

    factory, user_id, cart_id, _ = cart_database

    class MemoryRedis:
        def __init__(self):
            self.values = {}

        async def get(self, key):
            return self.values.get(key)

        async def set(self, key, value, *, ttl_seconds):
            self.values[key] = value

    redis = MemoryRedis()
    cache = CartCacheService()
    started = asyncio.Event()

    async def read():
        async with factory() as session:
            started.set()
            method = CartService().get_cart_summary if summary else CartService().get_current_cart
            return await method(
                session=session, redis_service=redis, cart_cache_service=cache,
                cart_repository=CartRepository(), cart_item_repository=CartItemRepository(),
                product_repository=ProductRepository(), promo_code_repository=PromoCodeRepository(),
                cart_calculator_service=CartCalculatorService(),
                user=SimpleNamespace(id=user_id, is_active=True, is_deleted=False),
            )

    async with factory() as writer:
        await CartRepository().get_by_user_id(session=writer, user_id=user_id, for_update=True)
        item = (await CartItemRepository().get_by_cart_id(session=writer, cart_id=cart_id))[0]
        item.quantity = Decimal("2")
        item.total_price = Decimal("2")
        await writer.flush()
        task = asyncio.create_task(read())
        await asyncio.wait_for(started.wait(), timeout=5)
        await asyncio.sleep(0.1)
        await writer.commit()
        response = await asyncio.wait_for(task, timeout=5)

    assert response.total_quantity == Decimal("2")
    cached = await (cache.get_summary if summary else cache.get_cart)(redis_service=redis, user_id=user_id)
    assert cached.total_quantity == Decimal("2")
