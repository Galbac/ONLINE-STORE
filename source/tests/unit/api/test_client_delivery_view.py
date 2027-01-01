from datetime import date
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException

from source.api.api_v1.views.address_search import suggest_delivery_address
from source.api.api_v1.views.delivery import (
    calculate_delivery,
    get_delivery_options,
    get_delivery_time_slots,
    get_pickup_point,
    get_pickup_points,
)
from source.errors.delivery import (
    DeliveryAddressNotFoundError,
    DeliveryDateInPastError,
    DeliveryMinOrderAmountError,
    PickupPointNotFoundError,
)
from source.schemas.pydantic.address_search import SearchPreferences, SearchQuery
from source.schemas.pydantic.delivery import (
    DeliveryCalculateResponse,
    DeliveryOptionItemResponse,
    DeliveryOptionsResponse,
    DeliveryTimeSlotsResponse,
    PickupPointDetailResponse,
    PickupPointListResponse,
)


def unwrap(fn):
    return getattr(fn, "__dishka_orig_func__", fn)


@pytest.mark.asyncio
async def test_guest_delivery_suggestions_follow_website_route_and_limit_by_ip():
    redis = MagicMock()
    pipeline = MagicMock()
    redis.pipeline.return_value.__aenter__.return_value = pipeline
    pipeline.execute = AsyncMock(side_effect=[(60, False), (61, False)])
    repository = AsyncMock()
    repository.get.return_value = None
    request = SimpleNamespace(client=SimpleNamespace(host="192.0.2.1"))
    query = SearchQuery(kind="city", query="Кизляр")
    suggest = unwrap(suggest_delivery_address)
    with patch("source.services.address_search.search", new_callable=AsyncMock) as search:
        await suggest(request, query, object(), redis, repository)
        pipeline.incr.assert_called_once_with("address-limit:ip:192.0.2.1")
        with pytest.raises(HTTPException) as error:
            await suggest(request, query, object(), redis, repository)
        assert error.value.status_code == 429
        search.assert_awaited_once_with(query, "website", SearchPreferences(), redis)


# ---------------------------------------------------------
# GET /delivery/options
# ---------------------------------------------------------

@pytest.mark.asyncio
async def test_get_delivery_options_success():
    service = AsyncMock()
    service.get_options.return_value = DeliveryOptionsResponse(
        delivery=DeliveryOptionItemResponse(
            enabled=True,
            title="Курьерская доставка",
            min_order_amount=Decimal("500.00"),
            base_price=Decimal("150.00"),
        ),
        pickup=DeliveryOptionItemResponse(
            enabled=True,
            title="Самовывоз",
            min_order_amount=Decimal("0.00"),
            base_price=Decimal("0.00"),
        ),
    )

    response = await unwrap(get_delivery_options)(
        session=AsyncMock(),
        redis_service=AsyncMock(),
        delivery_service=service,
        delivery_cache_service=AsyncMock(),
        delivery_settings_repository=AsyncMock(),
        pickup_point_repository=AsyncMock(),
    )

    assert response.delivery.enabled is True
    assert response.pickup.enabled is True


# ---------------------------------------------------------
# GET /delivery/pickup-points
# ---------------------------------------------------------

@pytest.mark.asyncio
async def test_get_pickup_points_success():
    service = AsyncMock()
    service.get_pickup_points.return_value = PickupPointListResponse(
        items=[],
        total=0,
        limit=50,
        offset=0,
    )

    response = await unwrap(get_pickup_points)(
        city=None,
        only_active=True,
        limit=50,
        offset=0,
        session=AsyncMock(),
        redis_service=AsyncMock(),
        delivery_service=service,
        delivery_cache_service=AsyncMock(),
        pickup_point_repository=AsyncMock(),
    )

    assert response.total == 0


# ---------------------------------------------------------
# GET /delivery/pickup-points/{point_id}
# ---------------------------------------------------------

@pytest.mark.asyncio
async def test_get_pickup_point_success():
    service = AsyncMock()
    service.get_pickup_point_by_id.return_value = PickupPointDetailResponse(
        id=1,
        name="Центральный склад",
        address="ул. Ленина, 1",
        city="Кизляр",
        is_active=True,
    )

    response = await unwrap(get_pickup_point)(
        point_id=1,
        session=AsyncMock(),
        redis_service=AsyncMock(),
        delivery_service=service,
        delivery_cache_service=AsyncMock(),
        pickup_point_repository=AsyncMock(),
    )

    assert response.id == 1
    assert response.name == "Центральный склад"


@pytest.mark.asyncio
async def test_get_pickup_point_not_found():
    service = AsyncMock()
    service.get_pickup_point_by_id.side_effect = PickupPointNotFoundError

    with pytest.raises(HTTPException) as exc:
        await unwrap(get_pickup_point)(
            point_id=999,
            session=AsyncMock(),
            redis_service=AsyncMock(),
            delivery_service=service,
            delivery_cache_service=AsyncMock(),
            pickup_point_repository=AsyncMock(),
        )
    assert exc.value.status_code == 404


# ---------------------------------------------------------
# GET /delivery/time-slots
# ---------------------------------------------------------

@pytest.mark.asyncio
async def test_get_delivery_time_slots_success():
    service = AsyncMock()
    service.get_available_slots.return_value = DeliveryTimeSlotsResponse(
        date=date(2026, 9, 21),
        delivery_type="delivery",
        items=[],
    )

    response = await unwrap(get_delivery_time_slots)(
        date_=date(2026, 9, 21),
        delivery_type="delivery",
        pickup_point_id=None,
        address_id=None,
        city=None,
        session=AsyncMock(info={}),
        redis_service=AsyncMock(),
        delivery_time_slot_service=service,
        delivery_cache_service=AsyncMock(),
        delivery_settings_repository=AsyncMock(),
        delivery_time_slot_repository=AsyncMock(),
        pickup_point_repository=AsyncMock(),
        order_repository=AsyncMock(),
    )

    assert response.date == date(2026, 9, 21)


@pytest.mark.asyncio
async def test_get_delivery_time_slots_past_date():
    service = AsyncMock()
    service.get_available_slots.side_effect = DeliveryDateInPastError

    with pytest.raises(HTTPException) as exc:
        await unwrap(get_delivery_time_slots)(
            date_=date(2020, 1, 1),
            delivery_type="delivery",
            pickup_point_id=None,
            address_id=None,
            city=None,
            session=AsyncMock(),
            redis_service=AsyncMock(),
            delivery_time_slot_service=service,
            delivery_cache_service=AsyncMock(),
            delivery_settings_repository=AsyncMock(),
            delivery_time_slot_repository=AsyncMock(),
            pickup_point_repository=AsyncMock(),
            order_repository=AsyncMock(),
        )
    assert exc.value.status_code == 400


# ---------------------------------------------------------
# POST /delivery/calculate
# ---------------------------------------------------------

@pytest.mark.asyncio
async def test_calculate_delivery_success():
    service = AsyncMock()
    service.calculate.return_value = DeliveryCalculateResponse(
        delivery_price=Decimal("150.00"),
        available=True,
        message="Доставка возможна",
    )

    body = {
        "city": "Кизляр",
        "street": "Ленина",
        "house": "10",
        "order_amount": 1000.0,
    }

    response = await unwrap(calculate_delivery)(
        body=body,
        session=AsyncMock(info={}),
        redis_service=AsyncMock(),
        delivery_service=service,
        delivery_zone_service=AsyncMock(),
        delivery_cache_service=AsyncMock(),
        delivery_settings_repository=AsyncMock(),
        delivery_zone_repository=AsyncMock(),
        address_repository=AsyncMock(),
    )

    assert response.delivery_price == Decimal("150.00")
    assert response.available is True


@pytest.mark.asyncio
async def test_calculate_delivery_min_amount_error():
    service = AsyncMock()
    service.calculate.side_effect = DeliveryMinOrderAmountError

    body = {
        "city": "Кизляр",
        "street": "Ленина",
        "house": "10",
        "order_amount": 50.0,
    }

    with pytest.raises(HTTPException) as exc:
        await unwrap(calculate_delivery)(
            body=body,
            session=AsyncMock(),
            redis_service=AsyncMock(),
            delivery_service=service,
            delivery_zone_service=AsyncMock(),
            delivery_cache_service=AsyncMock(),
            delivery_settings_repository=AsyncMock(),
            delivery_zone_repository=AsyncMock(),
            address_repository=AsyncMock(),
        )
    assert exc.value.status_code == 400
    assert "минимальн" in exc.value.detail.lower()


@pytest.mark.asyncio
async def test_calculate_delivery_address_not_found():
    service = AsyncMock()
    service.calculate.side_effect = DeliveryAddressNotFoundError

    body = {
        "city": "Несуществующий",
        "street": "Улица",
        "house": "1",
        "order_amount": 1000.0,
    }

    with pytest.raises(HTTPException) as exc:
        await unwrap(calculate_delivery)(
            body=body,
            session=AsyncMock(),
            redis_service=AsyncMock(),
            delivery_service=service,
            delivery_zone_service=AsyncMock(),
            delivery_cache_service=AsyncMock(),
            delivery_settings_repository=AsyncMock(),
            delivery_zone_repository=AsyncMock(),
            address_repository=AsyncMock(),
        )
    assert exc.value.status_code == 404


@pytest.mark.asyncio
async def test_calculate_delivery_with_cart_total_and_address_id():
    service = AsyncMock()
    service.calculate.return_value = DeliveryCalculateResponse(
        delivery_price=Decimal("0.00"),
        available=True,
        message="Бесплатная доставка",
    )

    body = {
        "delivery_type": "delivery",
        "cart_total": "41070.00000",
        "address_id": 75,
        "city": "г. Кизляр",
    }

    with patch("source.api.api_v1.views.delivery.resolve_current_user", new=AsyncMock(return_value=SimpleNamespace(id=1))):
        response = await unwrap(calculate_delivery)(
            body=body,
            authorization="Bearer test_token",
            session=AsyncMock(info={}),
            redis_service=AsyncMock(),
            delivery_service=service,
            delivery_zone_service=AsyncMock(),
            delivery_cache_service=AsyncMock(),
            delivery_settings_repository=AsyncMock(),
            delivery_zone_repository=AsyncMock(),
            address_repository=AsyncMock(),
        )

    assert response.available is True
    assert response.delivery_price == Decimal("0.00")
    service.calculate.assert_called_once()
    called_data = service.calculate.call_args.kwargs["data"]
    assert called_data.order_amount == Decimal("41070.00000")
    assert called_data.address_id == 75


@pytest.mark.asyncio
async def test_calculate_delivery_validation_error_returns_localized_field_detail():
    # Negative order amount triggers pydantic validation error
    body = {
        "city": "Кизляр",
        "street": "Ленина",
        "house": "10",
        "order_amount": -50,
    }

    with pytest.raises(HTTPException) as exc:
        await unwrap(calculate_delivery)(
            body=body,
            authorization=None,
            session=AsyncMock(),
            redis_service=AsyncMock(),
            delivery_service=AsyncMock(),
            delivery_zone_service=AsyncMock(),
            delivery_cache_service=AsyncMock(),
            delivery_settings_repository=AsyncMock(),
            delivery_zone_repository=AsyncMock(),
            address_repository=AsyncMock(),
        )

    assert exc.value.status_code == 400
    assert "order_amount" in exc.value.detail or "Сумма заказа" in exc.value.detail
    assert "должно быть больше" in exc.value.detail


@pytest.mark.asyncio
@pytest.mark.parametrize("method", ["delivery", "pickup"])
async def test_checkout_schedule_is_scoped_without_mutating_cached_quote_or_slots(method):
    from source.utils.schedule import get_default_schedule

    week = get_default_schedule()
    week[0]["open_time"] = "10:00"
    points = AsyncMock()
    points.get_active_by_id.return_value = SimpleNamespace(schedule=week)
    session = AsyncMock(info={"store_id": 2})
    settings = AsyncMock()
    settings.get_settings.return_value = SimpleNamespace(has_time_slots=True)
    intervals = AsyncMock()
    intervals.has_intervals.return_value = True
    service = AsyncMock()
    quote = DeliveryCalculateResponse(available=True, message="OK", delivery_price=0)
    service.calculate.return_value = quote
    pickup = 5 if method == "pickup" else None
    store = pickup or 2
    body = {"delivery_type": method, "order_amount": 2000}
    if pickup:
        body["pickup_point_id"] = pickup
    else:
        body.update(city="Кизляр", street="Мира", house="1")
    result = await unwrap(calculate_delivery)(
        body=body, session=session, delivery_service=service, delivery_settings_repository=settings,
        pickup_point_repository=points, slot_repository=intervals,
    )
    points.get_active_by_id.assert_awaited_once_with(session=session, pickup_point_id=store)
    intervals.has_intervals.assert_awaited_once_with(session=session, delivery_type=method, store_id=store)
    assert result.order_window.requires_slot
    assert quote.order_window is None

    monday = date(2030, 4, 1)
    slots = DeliveryTimeSlotsResponse(
        date=monday, delivery_type=method, items=[
            dict(id=1, start_time="09:00", end_time="11:00", label="Утро", available=True),
            dict(id=2, start_time="10:00", end_time="11:00", label="День", available=True),
            dict(id=3, start_time="21:00", end_time="23:00", label="Вечер", available=True),
        ],
    )
    service.get_available_slots.return_value = slots
    response = await unwrap(get_delivery_time_slots)(
        date_=monday, delivery_type=method, city=None, address_id=None, pickup_point_id=pickup,
        session=session, delivery_time_slot_service=service, pickup_point_repository=points,
    )
    points.get_active_by_id.assert_awaited_with(session=session, pickup_point_id=store)
    assert [slot.id for slot in response.items] == [2]
    assert len(slots.items) == 3
