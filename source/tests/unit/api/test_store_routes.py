from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import HTTPException, Response
from pydantic import ValidationError

from source.api.api_v1.views import delivery, realtime
from source.config.settings import settings
from source.schemas.pydantic.delivery import StoreRouteRequest
from source.services.store_routes import parse_route


def feature(coords):
    return {"features": [{
        "properties": {"track-length": "1820", "total-time": "279"},
        "geometry": {"type": "LineString", "coordinates": coords},
    }]}


def test_line_preserves_lon_lat_and_both_endpoints():
    coords = [[46 + i / 10000, 43.84, 12] for i in range(6001)]
    result = parse_route(feature(coords))
    assert result.distance_m == 1820 and result.duration_s == 279
    assert 2 <= len(result.geometry) <= 2000
    assert result.geometry[0] == (46, 43.84)
    assert result.geometry[-1] == (46.6, 43.84)


@pytest.mark.parametrize("coords", [[], [[1, 2]], [[1, 2], [1, 91]], [[181, 0], [3, 5]]])
def test_invalid_geometry(coords):
    with pytest.raises(ValueError):
        parse_route(feature(coords))


@pytest.mark.parametrize("change", [
    {"latitude": 91}, {"longitude": -181}, {"latitude": True}, {"latitude": float("nan")},
    {"longitude": "47"}, {"mode": "custom"}, {"destination": [43, 46]},
])
def test_invalid_request(change):
    with pytest.raises(ValidationError):
        StoreRouteRequest.model_validate({"latitude": 43, "longitude": 46} | change)


@pytest.mark.asyncio
@pytest.mark.parametrize("case,status", [
    ("ok", 200), ("disabled", 404), ("map_off", 404), ("nearby_off", 404), ("missing", 404), ("no_coords", 404),
    ("limit", 429), ("unavailable", 503), ("unconfigured", 404),
])
async def test_guest_route(monkeypatch, case, status):
    monkeypatch.setattr(settings.delivery_pickup_points, "brouter_url", "" if case == "unconfigured" else "http://localhost")
    request = SimpleNamespace(client=SimpleNamespace(host="192.0.2.1"))
    response, redis = Response(), MagicMock()
    pipe = MagicMock()
    redis.pipeline.return_value.__aenter__.return_value = pipe
    pipe.execute = AsyncMock(return_value=(31 if case == "limit" else 1, True))
    stores, points = AsyncMock(), AsyncMock()
    stores.get.return_value = SimpleNamespace(mobile_home={
        "nearby_stores_enabled": case != "nearby_off",
        "store_map_enabled": case != "map_off", "store_routes_enabled": case != "disabled",
    })
    points.get_active_by_id.return_value = None if case == "missing" else SimpleNamespace(
        latitude=None if case == "no_coords" else 43.85, longitude=46.72,
    )
    route = parse_route(feature([[46.71, 43.84], [46.72, 43.85]]))
    calculate = AsyncMock(return_value=None if case == "unavailable" else route)
    monkeypatch.setattr(delivery, "store_route", calculate)
    handler = delivery.get_store_route.__dishka_orig_func__
    payload = StoreRouteRequest(latitude=43.84, longitude=46.71, mode="walk")
    session = object()
    args = (1, payload, request, response, session, redis, stores, points)
    if case == "ok":
        assert await handler(*args) == route
        assert response.headers["Cache-Control"] == "no-store"
        points.get_active_by_id.assert_awaited_once_with(session=session, pickup_point_id=1)
        calculate.assert_awaited_once_with(payload, latitude=43.85, longitude=46.72)
    else:
        with pytest.raises(HTTPException) as exc:
            await handler(*args)
        assert exc.value.status_code == status
        if case != "unavailable":
            calculate.assert_not_awaited()


def socket(*frames, origin=None):
    ws = MagicMock()
    ws.headers = {"origin": origin} if origin else {}
    ws.client.host = "192.0.2.1"
    ws.app.state.dishka_container.get = AsyncMock()
    ws.accept, ws.send_json, ws.close = AsyncMock(), AsyncMock(), AsyncMock()
    ws.receive = AsyncMock(side_effect=[
        *[{"type": "websocket.receive", "text": raw} for raw in frames],
        {"type": "websocket.disconnect"},
    ])
    return ws


@pytest.mark.asyncio
@pytest.mark.parametrize("raw", [
    "", "x" * 513, "{}", '{"request_id":1,"latitude":91,"longitude":46}',
    '{"request_id":1,"latitude":43,"longitude":46,"mode":"bike"}',
    '{"request_id":1,"latitude":43,"longitude":46,"point_id":3}',
])
async def test_bad_socket_frame(raw):
    ws = socket(raw)
    await realtime.store_route_socket(ws, 1)
    ws.close.assert_awaited_once_with(4400)
    ws.send_json.assert_not_awaited()


@pytest.mark.asyncio
async def test_foreign_origin():
    ws = socket(origin="https://other.invalid")
    await realtime.store_route_socket(ws, 1)
    ws.accept.assert_not_awaited()
    ws.close.assert_awaited_once_with(1008)


@pytest.mark.asyncio
async def test_route_socket_rechecks_shop_and_releases_session(monkeypatch):
    ws = socket(
        '{"request_id":1,"latitude":43.84,"longitude":46.71}',
        '{"request_id":2,"latitude":43.85,"longitude":46.72,"mode":"car"}',
        '{"request_id":3,"latitude":43.86,"longitude":46.73}',
    )
    factory = MagicMock()
    monkeypatch.setattr(realtime.db_helper, "session_factory", factory)
    destination = AsyncMock(side_effect=[(43.86, 46.73), (43.86, 46.73), HTTPException(404, "Отключено")])
    monkeypatch.setattr(realtime, "route_destination", destination)
    history = []

    async def calculate(payload, **kwargs):
        assert factory.return_value.__aexit__.await_count == payload.request_id
        history.append((payload.mode, payload.latitude))
        return parse_route(feature([[46.71, 43.84], [46.73, 43.86]]))

    monkeypatch.setattr(delivery, "store_route", calculate)
    await realtime.store_route_socket(ws, 1)
    assert history == [("walk", 43.84), ("car", 43.85)]
    assert destination.await_count == 3
    assert all(c.args[:2] == (1, "192.0.2.1") for c in destination.await_args_list)
    messages = [call.args[0] for call in ws.send_json.await_args_list]
    assert [m["request_id"] for m in messages] == [1, 2, 3]
    assert messages[1]["route"]["distance_m"] == 1820
    assert messages[2] == {"request_id": 3, "error": "Отключено", "status": 404}
    ws.close.assert_awaited_once_with(1000)
