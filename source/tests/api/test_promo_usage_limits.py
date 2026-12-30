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
from source.repositories.promo_code import PromoCodeRepository, PromoCodeUsageRepository
from source.tests.api.test_staff_operation_boundaries import staff_api
from source.tests.api.test_telegram_notification_channels import call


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
async def test_coupon_publication_requires_explicit_opt_in(staff_api):
    api, admin = staff_api
    url = "/api/profile/coupons"
    assert (await call(api, url))[0] == 401
    for query in ("page=-1", "limit=0", "used=unknown"):
        assert (await call(api, f"{url}?{query}", token=admin))[0] == 400
    code = "COUPON" + uuid4().hex[:12].upper()
    status, created = await call(api, "/api/admin/promo-codes", "POST", {
        "code": code, "name": "Проверка публикации", "discount_type": "percent", "discount_value": "15",
    }, admin)
    assert status == 201, created
    path = f"/api/admin/promo-codes/{created['id']}"
    try:
        assert created["show_in_app"] is False
        assert (await call(api, path, "PATCH", {"show_in_app": "true"}, admin))[0] == 400
        for enabled in (False, True, False):
            status, details = await call(api, path, "PATCH", {"show_in_app": enabled}, admin)
            assert status == 200 and details["show_in_app"] is enabled
            status, offers = await call(api, url, token=admin)
            assert status == 200
            assert any(row["code"] == code for row in offers["items"]) is enabled
    finally:
        assert (await call(api, path, "DELETE", token=admin))[0] == 200


@pytest.mark.asyncio
async def test_coupon_visibility_limits_and_personal_history(usage_database):
    session, users, codes, _ = usage_database
    repo = PromoCodeRepository()

    async def visible(owner, used=False, coupon_id=None):
        await session.flush()
        items, _ = await repo.app_coupons(session=session, user_id=owner.id, used=used, page=1, limit=100, coupon_id=coupon_id)
        return {p.id for p in items} & {p.id for p in codes}

    a, b = codes
    assert not await visible(users[0]) and not await visible(users[0], True)
    a.show_in_app = b.show_in_app = True
    a.per_user_usage_limit = 1
    b.usage_limit = 1
    assert await visible(users[0]) == {b.id}
    assert await visible(users[0], coupon_id=b.id) == {b.id}
    assert not await visible(users[0], coupon_id=a.id)
    assert await visible(users[0], True) == {a.id}
    assert await visible(users[1], True) == {a.id}
    a.per_user_usage_limit = 2
    assert await visible(users[0]) == {a.id, b.id}
    assert await visible(users[0], coupon_id=a.id) == {a.id}
    a.usage_limit = 2
    b.is_active = False
    assert not await visible(users[0])
    a.is_deleted = True
    assert not await visible(users[1], True)
    a.is_deleted = False
    a.usage_limit = None
    a.ends_at = func.now()
    assert not await visible(users[1])
    a.ends_at = None
    a.show_in_app = False
    b.is_active = True
    session.add(PromoCodeUsage(user_id=users[0].id, promo_code_id=b.id, status="confirmed"))
    assert await visible(users[0], True) == {b.id}
    assert not await visible(users[1], True)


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
    await repository.confirm_by_order_id(session=session, order_id=order.id)
    assert await session.scalar(select(PromoCodeUsage.status).where(PromoCodeUsage.order_id == order.id)) == "cancelled"


@pytest.mark.asyncio
async def test_handoff_confirms_only_the_requested_reservation_once(usage_database):
    session, users, codes, order = usage_database
    repository = PromoCodeUsageRepository()
    usage = await session.scalar(select(PromoCodeUsage).where(PromoCodeUsage.order_id == order.id))
    assert usage.status == "reserved"
    await repository.confirm_by_order_id(session=session, order_id=order.id + 1)
    await session.refresh(usage)
    assert usage.status == "reserved"
    for _ in range(2):
        await repository.confirm_by_order_id(session=session, order_id=order.id)
        await session.refresh(usage)
        assert usage.status == "confirmed"
        assert await repository.count_by_code(session=session, promo_code_id=codes[0].id) == 2
        assert await repository.count_by_user_and_code(session=session, user_id=users[0].id, promo_code_id=codes[0].id) == 1
