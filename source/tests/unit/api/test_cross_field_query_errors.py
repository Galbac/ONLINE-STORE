from datetime import date
from decimal import Decimal
import inspect
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException
from pydantic.fields import FieldInfo

from source.api.api_v1.views.orders import get_my_orders
from source.api.api_v1.views.products import get_products
from source.api.api_v1.views.profile import get_profile_orders


@pytest.mark.asyncio
@pytest.mark.parametrize("endpoint,invalid,service_name", [
    (get_products, {"min_price": Decimal("100"), "max_price": Decimal("1")}, "product_service"),
    (get_my_orders, {"date_from": date(2026, 11, 27), "date_to": date(2026, 10, 1)}, "order_service"),
    (get_profile_orders, {"date_from": date(2026, 11, 27), "date_to": date(2026, 10, 1)}, "profile_service"),
])
async def test_reversed_query_ranges_are_client_errors_before_service_call(endpoint, invalid, service_name):
    function = getattr(endpoint, "__dishka_orig_func__", endpoint)
    kwargs = {
        name: parameter.default.default
        for name, parameter in inspect.signature(function).parameters.items()
        if isinstance(parameter.default, FieldInfo)
    }
    service = AsyncMock()
    kwargs.update(invalid, session=SimpleNamespace(info={}), **{service_name: service})
    if service_name != "product_service":
        kwargs["current_user"] = SimpleNamespace(id=3)
    with pytest.raises(HTTPException) as exc:
        await function(**kwargs)
    assert exc.value.status_code == 400
    assert "дата" in exc.value.detail.lower() or "цена" in exc.value.detail.lower()
    assert not service.mock_calls
