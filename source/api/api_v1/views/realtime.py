import asyncio
import json
import time
from urllib.parse import urlsplit

from fastapi import APIRouter, HTTPException, WebSocket, WebSocketDisconnect
from pydantic import ValidationError
from redis.asyncio import Redis
from starlette.websockets import WebSocketState

from source.api.api_v1.views.delivery import calculate_route, route_destination
from source.api.api_v1.views.feedback import handle_support
from source.schemas.pydantic.feedback import FeedbackFrame
from source.utils.validation import format_validation_error_message, validate_no_null_characters
from source.api.dependencies import resolve_access_token, resolve_current_user_by_payload
from source.config.settings import settings
from source.db.db_helper import db_helper
from source.repositories.pickup_point import PickupPointRepository
from source.repositories.settings import SettingsRepository
from source.schemas.pydantic.constraints import DatabaseId
from source.schemas.pydantic.delivery import StoreRouteFrame
from source.services.realtime import PUBLIC, Audience, RealtimeHub, Subscriber
from source.services.redis import RedisService

router = APIRouter(prefix=settings.api.prefix)
ORDER_TOPICS = frozenset({"orders", "staff-orders"})
ORDER_UPDATE_INTERVAL = 2.0


async def identify(token, redis):
    if not token:
        return Audience(), None
    payload = await resolve_access_token(authorization=f"Bearer {token}", redis_service=redis)
    async with db_helper.session_factory() as session:
        user = await resolve_current_user_by_payload(token_payload=payload, session=session)
        return Audience(user.id, user.role, user.assigned_pickup_point_id), payload["exp"]


def socket_closed(ws: WebSocket) -> bool:
    return WebSocketState.DISCONNECTED in (ws.client_state, ws.application_state)


async def publish(ws, client, token, redis, expiry):
    verified = time.monotonic()
    next_order_update = 0.0
    deferred_orders: set[str] = set()
    while True:
        wait = 20 if not expiry else min(20, max(0, expiry - time.time()))
        if deferred_orders:
            wait = min(wait, max(0, next_order_update - time.monotonic()))
        try:
            await asyncio.wait_for(client.changed.wait(), timeout=wait)
            await asyncio.sleep(0.25)
        except TimeoutError:
            pass
        # The reader can finish before asyncio.wait cancels the writer.
        if socket_closed(ws):
            return
        topics = client.pending | deferred_orders
        client.pending.clear()
        client.changed.clear()
        if "disconnect" in topics:
            await ws.close(1013)
            return
        if expiry and expiry <= time.time():
            await ws.close(4401)
            return
        # Order topics invalidate every open order. Keep the first update fast
        # and flush the last one even if the burst stops before the deadline.
        now = time.monotonic()
        deferred_orders.clear()
        if topics & ORDER_TOPICS:
            if now < next_order_update:
                deferred_orders = topics & ORDER_TOPICS
                topics -= deferred_orders
                if not topics:
                    continue
            else:
                next_order_update = now + ORDER_UPDATE_INTERVAL
        if token and (now - verified >= 20 or not topics.issubset(PUBLIC)):
            audience, _ = await identify(token, redis)
            if socket_closed(ws):
                return
            verified = time.monotonic()
            if audience != client.audience:
                await ws.close(4401)
                return
        await asyncio.wait_for(ws.send_json({"topics": sorted(topics)}), timeout=5)


def allowed_origin(ws: WebSocket) -> bool:
    origin = ws.headers.get("origin")
    if not origin or origin in settings.middleware.cors_origins:
        return True
    try:
        parsed = urlsplit(origin)
        return parsed.scheme in {"http", "https"} and parsed.netloc == ws.headers.get("host")
    except ValueError:
        return False


@router.websocket("/ws/store-route/{point_id}")
async def store_route_socket(ws: WebSocket, point_id: DatabaseId):
    if not allowed_origin(ws):
        await ws.close(1008)
        return
    await ws.accept()
    redis = await ws.app.state.dishka_container.get(Redis)
    host = ws.client.host if ws.client else "unknown"
    stores, points = SettingsRepository(), PickupPointRepository()
    timeout = 10
    try:
        while True:
            frame = await asyncio.wait_for(ws.receive(), timeout=timeout)
            if frame["type"] == "websocket.disconnect":
                return
            raw = frame.get("text") or ""
            if not raw or len(raw) > 512:
                await ws.close(4400)
                return
            try:
                payload = StoreRouteFrame.model_validate_json(raw)
            except ValueError:
                await ws.close(4400)
                return
            timeout = 120
            # Never publish coordinates to the shared event hub or hold a DB connection during routing.
            try:
                async with db_helper.session_factory() as session:
                    destination = await route_destination(point_id, host, session, redis, stores, points)
                route = await calculate_route(payload, destination)
                result = {"route": route.model_dump(mode="json")}
            except HTTPException as exc:
                result = {"status": exc.status_code, "error": exc.detail}
            await asyncio.wait_for(ws.send_json({"request_id": payload.request_id, **result}), timeout=5)
            if result.get("status") in (404, 429):
                await ws.close(1000)
                return
    except TimeoutError:
        await ws.close(1000)
    except WebSocketDisconnect:
        pass


async def receive_support(ws: WebSocket, token: str, redis: RedisService):
    host = ws.client.host if ws.client else "unknown"
    limits = await ws.app.state.dishka_container.get(Redis)
    while True:
        incoming = await ws.receive()
        if incoming["type"] == "websocket.disconnect" or socket_closed(ws):
            return
        raw = incoming.get("text")
        if not raw or len(raw) > 22 * 1024 * 1024:
            await ws.close(4400)
            return
        try:
            frame = FeedbackFrame.model_validate_json(raw)
        except ValueError:
            await ws.close(4400)
            return
        try:
            validate_no_null_characters(frame.data)
            payload = await resolve_access_token(authorization=f"Bearer {token}", redis_service=redis) if token else None
            group = "create" if frame.support == "create" else "chat"
            key = f"support:{group}:" + (f"user:{payload['user_id']}" if payload else f"guest:{host}")
            async with limits.pipeline() as pipe:
                pipe.incr(key)
                pipe.expire(key, 60, nx=True)
                count, _ = await pipe.execute()
            if count > (10 if group == "create" else 120):
                raise HTTPException(429, "Слишком много запросов. Повторите через минуту")
            async with db_helper.session_factory() as session:
                user = await resolve_current_user_by_payload(token_payload=payload, session=session) if payload else None
                response = await handle_support(frame, user, session)
                result = {"data": response.model_dump(mode="json")}
        except HTTPException as exc:
            if exc.status_code == 401 and token:
                raise
            result = {"status": exc.status_code, "error": exc.detail}
        except ValidationError as exc:
            result = {"status": 422, "error": "Проверьте данные обращения"}
            if frame.support == "create" and exc.title == "FeedbackCreateRequest":
                result["detail"] = [
                    {"loc": ["body", *issue["loc"]], "msg": format_validation_error_message(issue["msg"])}
                    for issue in exc.errors(include_input=False)
                    if issue["loc"] in {("name",), ("email",), ("phone",), ("message",), ("subject",), ("order_id",)}
                ]
        except ValueError:
            result = {"status": 422, "error": "Проверьте данные обращения"}
        if socket_closed(ws):
            return
        await asyncio.wait_for(ws.send_json({"request_id": frame.request_id, **result}), timeout=10)


@router.websocket("/ws")
async def realtime(ws: WebSocket):
    if not allowed_origin(ws):
        await ws.close(1008)
        return
    await ws.accept()
    hub: RealtimeHub = ws.app.state.realtime
    client = None
    tasks = set()
    try:
        # Keep credentials out of proxy logs and URLs. An empty token joins public topics only.
        frame = await asyncio.wait_for(ws.receive(), timeout=6)
        if frame["type"] == "websocket.disconnect":
            return
        raw = frame.get("text") or ""
        if len(raw) > 8250:
            await ws.close(4400)
            return
        message = json.loads(raw)
        token = message.get("token") if isinstance(message, dict) else None
        if not isinstance(token, str) or len(token) > 8192:
            await ws.close(4400)
            return
        redis = RedisService(await ws.app.state.dishka_container.get(Redis))
        audience, expiry = await identify(token, redis)
        await asyncio.wait_for(hub.connected.wait(), timeout=4)
        client = Subscriber(audience)
        hub.clients.add(client)
        await ws.send_json({"ready": True})
        reader = asyncio.create_task(receive_support(ws, token, redis))
        writer = asyncio.create_task(publish(ws, client, token, redis, expiry))
        tasks = {reader, writer}
        done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        if writer in done:
            await writer
        else:
            await reader
    except HTTPException:
        if not socket_closed(ws):
            await ws.close(4401)
    except (ValueError, KeyError):
        if not socket_closed(ws):
            await ws.close(4400)
    except TimeoutError:
        if not socket_closed(ws):
            await ws.close(1013)
    except WebSocketDisconnect:
        pass
    finally:
        if client:
            hub.clients.discard(client)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
