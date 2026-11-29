from datetime import date
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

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
