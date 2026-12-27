from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException, Response

from source.api.api_v1.views.mobile_home import mobile_home
from source.schemas.pydantic.public_settings import PublicStoreSettingsResponse


@pytest.mark.asyncio
@pytest.mark.parametrize("store_id", [None, 3, 6])
async def test_mobile_home_scopes_public_sections_and_respects_shelf_limit(store_id):
    session = SimpleNamespace(info={"store_id": store_id})
    delivery, categories, products, banners = (AsyncMock() for _ in range(4))
    page = {"items": [], "total": 0, "limit": 100, "offset": 0}
    delivery.get_pickup_points.return_value = page
    categories.get_categories.return_value = page
    products.get_products.return_value = {"items": [], "total": 0, "page": 1, "pages": 0, "limit": 7}
    banners.get_active_banners.return_value = {"items": [], "total": 0}
    response = Response()
    settings = PublicStoreSettingsResponse(shop_name="Победа", mobile_home={"shelf_limit": 7})
    handler = getattr(mobile_home, "__dishka_orig_func__", mobile_home)
    call = handler(
        response=response, session=session, redis=object(), settings=settings,
        delivery=delivery, delivery_cache=object(), points=object(),
        categories=categories, category_cache=object(), category_repo=object(),
        products=products, product_cache=object(), product_repo=object(),
        banners=banners, banner_repo=object(),
    )
    if store_id is None:
        with pytest.raises(HTTPException) as exc:
            await call
        assert exc.value.status_code == 404
        products.get_products.assert_not_awaited()
        return

    home = await call
    assert set(home.model_dump()) == {"store_id", "settings", "stores", "categories", "products", "banners"}
    assert response.headers["cache-control"] == "no-store"
    assert delivery.get_pickup_points.await_args.kwargs["query"].only_active
    assert categories.get_categories.await_args.kwargs["query"].store_id == store_id
    query = products.get_products.await_args.kwargs["query"]
    assert query.store_id == home.store_id == store_id
    assert query.limit == 7 and query.sort == "popular" and query.in_stock
    assert banners.get_active_banners.await_args.kwargs["channel"] == "app"
    assert banners.get_active_banners.await_args.kwargs["session"] is session
