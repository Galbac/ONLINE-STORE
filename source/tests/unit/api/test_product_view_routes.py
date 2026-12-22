from datetime import date
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from fastapi import HTTPException

from source.api.api_v1.views.products import track_product_view
from source.schemas.pydantic.product_view import ProductViewRequest
from source.services.product_view import product_view_dates


@pytest.mark.parametrize("period,start,end", [
    ("all", None, date(2026, 3, 31)),
    ("today", date(2026, 3, 31), date(2026, 3, 31)),
    ("yesterday", date(2026, 3, 30), date(2026, 3, 30)),
    ("week", date(2026, 3, 25), date(2026, 3, 31)),
    ("month", date(2026, 3, 1), date(2026, 3, 31)),
    ("3m", date(2026, 1, 1), date(2026, 3, 31)),
    ("6m", date(2025, 10, 1), date(2026, 3, 31)),
    ("12m", date(2025, 4, 1), date(2026, 3, 31)),
])
def test_product_view_periods(period, start, end):
    assert product_view_dates(period=period, today=date(2026, 3, 31)) == (start, end)


def test_product_view_custom_dates():
    today = date(2026, 12, 21)
    start = date(2024, 2, 29)
    assert product_view_dates(period="custom", today=today, date_from=start) == (start, start)
    assert product_view_dates(period="custom", today=today, date_from=start, date_to=today) == (start, today)
    for first, last in [(None, today), (today, start), (today, date(2026, 12, 22))]:
        with pytest.raises(ValueError):
            product_view_dates(period="custom", today=today, date_from=first, date_to=last)


@pytest.mark.asyncio
async def test_tracking_separates_guests_and_uses_account_across_browsers():
    track = getattr(track_product_view, "__dishka_orig_func__", track_product_view)
    repository, commiter = AsyncMock(), AsyncMock()
    repository.track.return_value = True
    identifiers = [uuid4(), uuid4()]
    for user in [None, SimpleNamespace(id=42)]:
        for visitor in identifiers:
            response = await track(
                product_id=5, body=ProductViewRequest(visitor_id=visitor), current_user=user,
                session=object(), repository=repository, commiter=commiter,
            )
            assert response.status_code == 204
    assert [call.kwargs["visitor_key"] for call in repository.track.await_args_list] == [
        f"g:{identifiers[0].hex}", f"g:{identifiers[1].hex}", "u:42", "u:42",
    ]
    assert commiter.commit.await_count == 4
    repository.track.return_value = False
    with pytest.raises(HTTPException) as exc:
        await track(
            product_id=99, body=ProductViewRequest(visitor_id=uuid4()), current_user=None,
            session=object(), repository=repository, commiter=commiter,
        )
    assert exc.value.status_code == 404
    assert commiter.commit.await_count == 4
