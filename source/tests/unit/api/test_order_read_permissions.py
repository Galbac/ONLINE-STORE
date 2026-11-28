from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException

from source.api.api_v1.views.orders import get_order_receipt, get_order_tracking
from source.db.models.choises.enum import UserRole
from source.services.order_tracking import OrderTrackingService


@pytest.mark.asyncio
@pytest.mark.parametrize("role", list(UserRole))
@pytest.mark.parametrize("owner", [True, False])
@pytest.mark.parametrize("endpoint", ["tracking", "receipt"])
async def test_order_metadata_requires_ownership_or_order_read_permission(role, owner, endpoint):
    user = SimpleNamespace(id=1 if owner else 2, role=role)
    repository = AsyncMock()
    repository.get_by_id.return_value = SimpleNamespace(
        id=7, user_id=1, order_number="ORDER-PRIVATE", status="cancelled",
        payment_status="unpaid", delivery_type="delivery",
        created_date=datetime.now(UTC), updated_date=datetime.now(UTC),
        cancelled_at=datetime.now(UTC), cancel_reason="Private cancellation reason",
    )
    history = AsyncMock()
    history.get_by_order_id.return_value = []
    route = get_order_tracking if endpoint == "tracking" else get_order_receipt
    arguments = dict(order_id=7, current_user=user, session=AsyncMock(), order_repository=repository)
    if endpoint == "tracking":
        arguments.update(order_status_history_repository=history, order_tracking_service=OrderTrackingService())
    original = getattr(route, "__dishka_orig_func__", route)
    allowed = owner or role in {UserRole.ADMIN, UserRole.MANAGER}
    if allowed:
        response = await original(**arguments)
        assert response.order_number == "ORDER-PRIVATE"
    else:
        with pytest.raises(HTTPException) as caught:
            await original(**arguments)
        assert caught.value.status_code == 404
        assert caught.value.detail == "Заказ не найден"
        history.get_by_order_id.assert_not_awaited()
