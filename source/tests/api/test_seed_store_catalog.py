from decimal import Decimal
from uuid import uuid4

import pytest
from sqlalchemy import delete, select

from scripts.seed_db import default_store_id, seed_customer_lists, seed_store_stocks
from source.db.models.cart import Cart
from source.db.models.cart_item import CartItem
from source.db.models.favorite import Favorite
from source.db.models.pickup_point import PickupPoint
from source.db.models.product import Product
from source.db.models.product_stock import ProductStock
from source.tests.api.test_profile_address_concurrency import address_database


@pytest.mark.asyncio
async def test_demo_lists_follow_the_stock_store_and_do_not_refill_a_paid_order(address_database):
    factory, user_id = address_database
    async with factory() as session:
        product = Product(
            name="Demo lists", slug="audit-lists-" + uuid4().hex,
            price=Decimal("101.50"), unit="шт", stock_quantity=4,
        )
        session.add(product)
        await session.flush()
        await seed_store_stocks(session, [product])
        store_id = await default_store_id(session)
        assert store_id is not None
        assert await session.scalar(
            select(ProductStock.pickup_point_id).where(ProductStock.product_id == product.id)
        ) == store_id

        await seed_customer_lists(session, user_id, None, [product], fill_cart=True)
        assert await session.scalar(select(Favorite.id).where(Favorite.user_id == user_id)) is None
        await seed_customer_lists(session, user_id, store_id, [product], fill_cart=False)
        assert await session.scalar(select(Cart.id).where(Cart.user_id == user_id)) is None
        assert await session.scalar(select(Favorite.store_id).where(Favorite.user_id == user_id)) == store_id

        for _ in range(2):
            await seed_customer_lists(session, user_id, store_id, [product], fill_cart=True)
        favorites = (await session.execute(
            select(Favorite.store_id, Favorite.product_id).where(Favorite.user_id == user_id)
        )).all()
        assert favorites == [(store_id, product.id)]
        rows = (await session.execute(
            select(Cart.store_id, Cart.promo_code_id, CartItem.product_id, CartItem.quantity, CartItem.total_price)
            .join(CartItem, CartItem.cart_id == Cart.id)
            .where(Cart.user_id == user_id)
        )).all()
        assert rows == [(store_id, None, product.id, 1, product.price)]


@pytest.mark.asyncio
async def test_demo_seed_assigns_stock_once_and_preserves_existing_store_assortment(address_database):
    factory, _ = address_database
    ids = []
    try:
        async with factory() as session:
            pickup_id = await session.scalar(select(PickupPoint.id).where(PickupPoint.is_active.is_(True), PickupPoint.is_deleted.is_(False)).order_by(PickupPoint.sort_order, PickupPoint.id).limit(1))
            assert pickup_id is not None
            products = [Product(name="Audit seed store", slug="audit-seed-store-" + uuid4().hex, price=100, unit="шт", stock_quantity=quantity, reserved_quantity=reserved, low_stock_threshold=2) for quantity, reserved in [(11, 3), (7, 1)]]
            session.add_all(products)
            await session.flush()
            ids = [product.id for product in products]
            session.add(ProductStock(product_id=products[1].id, pickup_point_id=pickup_id, stock_quantity=7, reserved_quantity=1, price=Decimal("89.90")))
            await session.flush()
            await seed_store_stocks(session, products)
            await seed_store_stocks(session, products)
            await session.commit()
        async with factory() as session:
            stocks = (await session.scalars(select(ProductStock).where(ProductStock.product_id.in_(ids)).order_by(ProductStock.product_id))).all()
            assert len(stocks) == 2
            assert (stocks[0].pickup_point_id, stocks[0].stock_quantity, stocks[0].reserved_quantity, stocks[0].low_stock_threshold) == (pickup_id, 11, 3, 2)
            assert (stocks[1].stock_quantity, stocks[1].reserved_quantity, stocks[1].price) == (7, 1, Decimal("89.90"))
    finally:
        if ids:
            async with factory() as session:
                await session.execute(delete(ProductStock).where(ProductStock.product_id.in_(ids)))
                await session.execute(delete(Product).where(Product.id.in_(ids)))
                await session.commit()
