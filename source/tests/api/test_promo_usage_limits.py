import os
from decimal import Decimal
from uuid import uuid4

import pytest
import pytest_asyncio
from sqlalchemy import func, select
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from source.db.models.order import Order
from source.db.models.promo_code import PromoCode, PromoCodeUsage
from source.db.models.user import User
from source.repositories.promo_code import PromoCodeUsageRepository


@pytest_asyncio.fixture
async def usage_database():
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
                users = [User(name="Promo usage regression", phone="+7999" + str(uuid4().int % 10**7).zfill(7), password_hash="audit-unused-password") for _ in range(2)]
                codes = [PromoCode(code="COUNT" + stamp + str(i), name="Promo usage regression", discount_type="fixed_amount", discount_value=Decimal("10")) for i in range(2)]
                session.add_all(users + codes)
                await session.flush()
                order = Order(user_id=users[0].id, order_number="PC" + stamp, status="pending", delivery_type="pickup", final_price=Decimal("100"), customer_name="Promo usage regression", customer_phone=users[0].phone)
                session.add(order)
                await session.flush()
                session.add_all([
                    PromoCodeUsage(promo_code_id=codes[0].id, user_id=users[0].id, order_id=order.id, status="reserved"),
                    PromoCodeUsage(promo_code_id=codes[0].id, user_id=users[1].id, status="confirmed"),
                    PromoCodeUsage(promo_code_id=codes[0].id, user_id=users[0].id, status="cancelled"),
                    PromoCodeUsage(promo_code_id=codes[1].id, user_id=users[1].id, status="cancelled"),
                ])
                await session.flush()
                yield session, users, codes, order
            finally:
                await session.rollback()
    finally:
        await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize("scope", ["global", "user", "admin", "grouped"])
async def test_cancelled_uses_do_not_consume_public_or_admin_limits(usage_database, scope):
    session, users, codes, _ = usage_database
    repository = PromoCodeUsageRepository()
    if scope == "global":
        assert await repository.count_by_code(session=session, promo_code_id=codes[0].id) == 2
    elif scope == "user":
        assert await repository.count_by_user_and_code(session=session, user_id=users[0].id, promo_code_id=codes[0].id) == 1
    elif scope == "admin":
        assert await repository.count_by_promo_code_id(session=session, promo_code_id=codes[0].id) == 2
    else:
        counts = await repository.count_grouped_by_promo_code_ids(session=session, promo_code_ids=[c.id for c in codes])
        assert counts.get(codes[0].id, 0) == 2
        assert counts.get(codes[1].id, 0) == 0


@pytest.mark.asyncio
async def test_order_cancellation_releases_once_and_keeps_usage_history(usage_database):
    session, users, codes, order = usage_database
    repository = PromoCodeUsageRepository()
    for _ in range(2):
        await repository.cancel_by_order_id(session=session, order_id=order.id)
        assert await repository.count_by_code(session=session, promo_code_id=codes[0].id) == 1
        assert await repository.count_by_user_and_code(session=session, user_id=users[0].id, promo_code_id=codes[0].id) == 0
        history = await session.scalar(select(func.count(PromoCodeUsage.id)).where(PromoCodeUsage.promo_code_id == codes[0].id))
        assert history == 3
