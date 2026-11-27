from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException

from source.api.api_v1.views.orders import repeat_order
from source.errors.auth import (
    InactiveUserError,
    OrderAccessDeniedError,
    OrderItemsNotFoundError,
    OrderNotFoundError,
    RepeatOrderUnavailableError,
)
from source.schemas.pydantic.order import RepeatOrderRequest


@pytest.mark.asyncio
async def test_repeat_order_commits_before_returning_cart():
    commiter = AsyncMock()
    service = AsyncMock()
    response = await repeat_order.__dishka_orig_func__(
        order_id=1, body=RepeatOrderRequest(), current_user=SimpleNamespace(id=1),
        order_service=service, commiter=commiter,
    )
    assert response is service.repeat_order.return_value
    commiter.commit.assert_awaited_once()
    commiter.rollback.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("error,status", [
    (InactiveUserError, 403),
    (OrderNotFoundError, 404),
    (OrderAccessDeniedError, 404),
    (OrderItemsNotFoundError, 404),
    (RepeatOrderUnavailableError, 409),
])
async def test_repeat_order_rolls_back_rejected_requests(error, status):
    commiter = AsyncMock()
    service = AsyncMock()
    service.repeat_order.side_effect = error()
    with pytest.raises(HTTPException) as caught:
        await repeat_order.__dishka_orig_func__(
            order_id=1, body=RepeatOrderRequest(), current_user=SimpleNamespace(id=1),
            order_service=service, commiter=commiter,
        )
    assert caught.value.status_code == status
    commiter.rollback.assert_awaited_once()
    commiter.commit.assert_not_awaited()
