import os
from datetime import datetime
from decimal import Decimal
from uuid import uuid4

import pytest
import pytest_asyncio
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from source.config.settings import settings
from source.db.models.category import Category
from source.db.models.discount import Discount, DiscountCategory, DiscountProduct
from source.db.models.product import Product
from source.repositories.discount import DiscountRepository
from source.repositories.product import ProductRepository
from source.schemas.pydantic.discount import ActiveDiscountsQueryParams, DiscountProductsQueryParams


@pytest_asyncio.fixture
async def discount_database():
    url = os.environ.get("GROCERY_AUDIT_DATABASE_URL")
    if not url:
        pytest.skip("Requires an explicitly selected local grocery_audit database")
    parsed = make_url(url)
    assert parsed.host in {"localhost", "127.0.0.1"} and parsed.database == "grocery_audit"
    engine = create_async_engine(url)
    try:
        async with async_sessionmaker(engine, expire_on_commit=False)() as session:
            try:
                yield session
            finally:
                await session.rollback()
    finally:
        await engine.dispose()


async def make_discount(session, target, *, legacy=False):
    stamp = uuid4().hex
    categories = [Category(name="Discount relation regression", slug=f"discount-relation-{stamp}-{i}") for i in range(3)]
    session.add_all(categories)
    await session.flush()
    products = [Product(name="Discount relation regression", slug=f"discount-relation-product-{stamp}-{i}", category_id=category.id, unit="шт", price=Decimal("80"), old_price=Decimal("100"), stock_quantity=10) for i, category in enumerate(categories)]
    session.add_all(products)
    await session.flush()
    discount = Discount(name="Discount relation regression", type=target, discount_type="percent", discount_value=Decimal("20"), applicable_product_id=products[0].id if target == "product" else None, applicable_category_id=categories[0].id if target == "category" else None)
    session.add(discount)
    await session.flush()
    if not legacy:
        for index in range(2):
            if target == "product":
                session.add(DiscountProduct(discount_id=discount.id, product_id=products[index].id))
            else:
                session.add(DiscountCategory(discount_id=discount.id, category_id=categories[index].id))
        await session.flush()
    return discount, products


@pytest.mark.asyncio
@pytest.mark.parametrize("target", ["product", "category"])
async def test_discount_feed_includes_all_linked_products_without_unrelated_products(discount_database, target):
    session = discount_database
    _, products = await make_discount(session, target)
    repository = ProductRepository()
    query = DiscountProductsQueryParams(in_stock=True, limit=100)
    found = await repository.get_discounted_products(session=session, query=query)
    ids = {item.id for item in found}
    assert {products[0].id, products[1].id} <= ids
    assert products[2].id not in ids


@pytest.mark.asyncio
@pytest.mark.parametrize("target", ["product", "category"])
async def test_active_discount_remains_when_only_additional_link_has_an_active_product(discount_database, target):
    session = discount_database
    discount, products = await make_discount(session, target)
    products[0].is_active = False
    await session.flush()
    query = ActiveDiscountsQueryParams(type=target, only_with_products=True, limit=100)
    repository = DiscountRepository()
    active = await repository.get_active(session=session, query=query, now=datetime.now(settings.tz))
    assert discount.id in {item.id for item in active}
    products[1].is_active = False
    await session.flush()
    active = await repository.get_active(session=session, query=query, now=datetime.now(settings.tz))
    assert discount.id not in {item.id for item in active}


@pytest.mark.asyncio
@pytest.mark.parametrize("target", ["product", "category"])
async def test_discount_feed_still_accepts_legacy_single_target_without_relation_rows(discount_database, target):
    session = discount_database
    discount, products = await make_discount(session, target, legacy=True)
    found = await ProductRepository().get_discounted_products(session=session, query=DiscountProductsQueryParams(limit=100))
    ids = {item.id for item in found}
    assert products[0].id in ids
    assert products[1].id not in ids
    assert discount.id in {item.id for item in await DiscountRepository().get_active(session=session, query=ActiveDiscountsQueryParams(type=target, limit=100), now=datetime.now(settings.tz))}
