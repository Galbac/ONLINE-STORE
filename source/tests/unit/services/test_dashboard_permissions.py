import sqlite3
from datetime import date
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from sqlalchemy.dialects import sqlite

from source.db.models.choises.enum import UserRole
from source.errors.auth import AdminAuthAccessDeniedError
from source.schemas.pydantic.admin_dashboard import AdminDashboardResponse
from source.services.admin_auth import PermissionService
from source.services.admin_dashboard import AdminDashboardService
from source.tests.unit.services.test_admin_dashboard_service import FakeRedisService, build_user, get_summary


@pytest.mark.asyncio
@pytest.mark.parametrize("role", list(UserRole))
@pytest.mark.parametrize("warm", [False, True])
async def test_dashboard_summary_scopes_sensitive_fields_without_poisoning_shared_cache(role, warm):
    redis = FakeRedisService()
    if warm:
        await get_summary(redis_service=redis)
    if role == UserRole.CUSTOMER:
        with pytest.raises(AdminAuthAccessDeniedError):
            await get_summary(redis_service=redis, user=build_user(role=role))
        return

    response = await get_summary(redis_service=redis, user=build_user(role=role))
    if role in {UserRole.ADMIN, UserRole.MANAGER}:
        assert response.sales is not None
        assert response.sales.today_amount == 125000
        assert response.recent_orders
        assert response.popular_products
    else:
        assert response.sales is None
        assert response.recent_orders == []
        assert response.popular_products == []
        assert response.products.total_active > 0

    admin = await get_summary(redis_service=redis)
    cached = AdminDashboardResponse.model_validate_json(redis.values["admin:dashboard:summary:v2:0"])
    assert admin.sales is not None and admin.sales.today_amount == 125000
    assert admin.recent_orders and admin.popular_products
    assert cached == admin


@pytest.mark.asyncio
@pytest.mark.parametrize("role", [UserRole.CUSTOMER, UserRole.CONTENT_MANAGER, UserRole.PICKER, UserRole.COURIER])
async def test_full_financial_analytics_requires_sales_permission_before_query(role):
    session = AsyncMock()
    with pytest.raises(AdminAuthAccessDeniedError):
        await AdminDashboardService().get_full_analytics(
            session=session, redis_service=AsyncMock(),
            user=SimpleNamespace(id=1, role=role, is_active=True, is_deleted=False),
            permission_service=PermissionService(), period="custom",
            date_from=date(2026, 5, 1), date_to=date(2026, 5, 2),
        )
    session.execute.assert_not_awaited()


@pytest.mark.asyncio
async def test_navigation_counts_filter_by_permission_and_exclude_deleted():
    db = sqlite3.connect(":memory:")
    db.row_factory = sqlite3.Row
    db.executescript("""
        CREATE TABLE products (id INTEGER, is_deleted BOOLEAN);
        CREATE TABLE categories (id INTEGER, is_deleted BOOLEAN);
        CREATE TABLE promo_codes (id INTEGER, is_deleted BOOLEAN);
        CREATE TABLE users (id INTEGER, role TEXT, is_deleted BOOLEAN);
        CREATE TABLE banners (id INTEGER, is_active BOOLEAN);
        CREATE TABLE uploads (id INTEGER, is_deleted BOOLEAN, is_public BOOLEAN, mime_type TEXT);
        INSERT INTO banners VALUES (1, 1), (2, 0);
        INSERT INTO uploads VALUES (1, 0, 1, 'image/webp'), (2, 1, 1, 'image/jpeg'),
                                   (3, 0, 0, 'image/png'), (4, 0, 1, 'application/pdf');
        CREATE TABLE feedbacks (id INTEGER, status TEXT);
        INSERT INTO products VALUES (1, 0), (2, 1);
        INSERT INTO categories VALUES (1, 0), (2, 0);
        INSERT INTO users VALUES (1, 'admin', 0), (2, 'courier', 0), (3, 'customer', 0),
                                 (4, 'customer', 1), (5, 'manager', 1);
        INSERT INTO feedbacks VALUES (1, 'new'), (2, 'resolved');
    """)

    async def execute(statement):
        sql = statement.compile(dialect=sqlite.dialect(), compile_kwargs={"literal_binds": True})
        result = MagicMock()
        result.mappings.return_value.one.return_value = db.execute(str(sql)).fetchone()
        return result

    session = AsyncMock()
    session.execute.side_effect = execute

    async def counts(role):
        return await AdminDashboardService().get_navigation_counts(
            session=session, user=build_user(role=role), permission_service=PermissionService(),
        )

    try:
        catalog = {"products": 1, "categories": 2}
        manager = {**catalog, "users": 1, "staff": 2, "feedback": 1}
        assert await counts(UserRole.ADMIN) == {**manager, "promo_codes": 0, "banners": 2, "uploads": 1}
        assert await counts(UserRole.MANAGER) == manager
        assert await counts(UserRole.CONTENT_MANAGER) == {**catalog, "uploads": 1}
        assert await counts(UserRole.COURIER) == {}
        assert session.execute.await_count == 3
    finally:
        db.close()
