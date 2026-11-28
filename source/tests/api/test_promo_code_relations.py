import os
from decimal import Decimal
from types import SimpleNamespace
from uuid import uuid4

import pytest
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from source.db.models.category import Category
from source.db.models.product import Product
from source.db.models.promo_code import PromoCode, PromoCodeCategory, PromoCodeProduct
from source.errors.auth import CartPromoCodeNotApplicableError
from source.repositories.promo_code import PromoCodeRepository
from source.services.promo_code import PromoCodeService


@pytest.mark.asyncio
@pytest.mark.parametrize("target", ["product", "category"])
@pytest.mark.parametrize("lookup", ["id", "code"])
async def test_real_promo_relations_are_available_to_cart_and_order_validation(target, lookup):
    url = os.environ.get("GROCERY_AUDIT_DATABASE_URL")
    if not url:
        pytest.skip("Requires an explicitly selected local grocery_audit database")
    parsed = make_url(url)
    assert parsed.host in {"localhost", "127.0.0.1"} and parsed.database == "grocery_audit"
    engine = create_async_engine(url)
    try:
        async with async_sessionmaker(engine, expire_on_commit=False)() as session:
            try:
                stamp = uuid4().hex
                categories = [Category(name="Promo relation regression", slug=f"promo-rel-{stamp}-{i}") for i in range(3)]
                session.add_all(categories)
                await session.flush()
                products = [Product(name="Promo relation regression", slug=f"promo-rel-product-{stamp}-{i}", category_id=c.id, unit="шт", price=Decimal("100"), stock_quantity=10) for i, c in enumerate(categories)]
                session.add_all(products)
                await session.flush()
                promo = PromoCode(code="REL" + stamp, name="Promo relation regression", discount_type="fixed_amount", discount_value=Decimal("10"), applicable_product_id=products[0].id if target == "product" else None, applicable_category_id=categories[0].id if target == "category" else None)
                session.add(promo)
                await session.flush()
                for i in range(2):
                    session.add(PromoCodeProduct(promo_code_id=promo.id, product_id=products[i].id) if target == "product" else PromoCodeCategory(promo_code_id=promo.id, category_id=categories[i].id))
                await session.flush()
                identifier, code = promo.id, promo.code
                allowed_id, forbidden_id = products[1].id, products[2].id
                product_categories = {p.id: p.category_id for p in products}
                session.expunge_all()
                repository = PromoCodeRepository()
                loaded = await repository.get_by_id(session=session, promo_code_id=identifier) if lookup == "id" else await repository.get_by_code(session=session, code=code)
                for validator in ["validate_promo_code", "validate_for_order"]:
                    def validate(product_id):
                        return getattr(PromoCodeService(), validator)(promo_code=loaded, cart=SimpleNamespace(promo_code_id=None), cart_items=[SimpleNamespace(product_id=product_id)], products_by_id={product_id: SimpleNamespace(category_id=product_categories[product_id], price=Decimal("100"), old_price=None)}, subtotal=Decimal("100"), total_usage_count=0, user_usage_count=0)
                    validate(allowed_id)
                    with pytest.raises(CartPromoCodeNotApplicableError):
                        validate(forbidden_id)
            finally:
                await session.rollback()
    finally:
        await engine.dispose()
