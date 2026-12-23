import asyncio
import json
from math import ceil, isfinite

import aiohttp

from source.config.settings import settings
from source.schemas.pydantic.delivery import StoreRouteRequest, StoreRouteResponse


def parse_route(data: dict) -> StoreRouteResponse:
    feature = data["features"][0]
    props = feature["properties"]
    geometry = feature["geometry"]
    coords = geometry["coordinates"]
    if geometry["type"] != "LineString" or not isinstance(coords, list) or len(coords) < 2:
        raise ValueError
    meters, seconds = float(props["track-length"]), float(props["total-time"])
    if not all(isfinite(v) and v >= 0 for v in (meters, seconds)):
        raise ValueError
    points = []
    # GeoJSON uses longitude first. Always keep the final point when sampling.
    step = ceil((len(coords) - 1) / 1999)
    for i, pair in enumerate(coords):
        if not isinstance(pair, list) or len(pair) < 2:
            raise ValueError
        lon, lat = pair[:2]
        if not (-180 <= lon <= 180 and -90 <= lat <= 90):
            raise ValueError
        if i % step == 0 or i == len(coords) - 1:
            points.append((lon, lat))
    return StoreRouteResponse(distance_m=round(meters), duration_s=round(seconds), geometry=points)


async def store_route(start: StoreRouteRequest, *, latitude: float, longitude: float) -> StoreRouteResponse | None:
    url = settings.delivery_pickup_points.brouter_url.rstrip("/") + "/brouter"
    params = {
        "lonlats": f"{start.longitude:.6f},{start.latitude:.6f}|{longitude:.6f},{latitude:.6f}",
        "profile": "car-fast" if start.mode == "car" else "walk",
        "alternativeidx": "0", "format": "geojson",
    }
    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=6), trust_env=False) as client:
            async with client.get(url, params=params, allow_redirects=False) as response:
                if response.status != 200:
                    return None
                body = bytearray()
                async for chunk in response.content.iter_chunked(65536):
                    body.extend(chunk)
                    if len(body) > 4 * 1024 * 1024:
                        return None
        return parse_route(json.loads(body))
    except (aiohttp.ClientError, asyncio.TimeoutError, ValueError, TypeError, LookupError, OverflowError):
        # Never include upstream URLs or coordinates in error logs.
        return None
