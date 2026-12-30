import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import WebSocket
from starlette.websockets import WebSocketState

from source.api.api_v1.views import realtime
from source.services.realtime import Audience, Subscriber


@pytest.mark.asyncio
@pytest.mark.parametrize("when", ["batch", "identity", "server_close"])
async def test_publish_stops_when_reader_disconnects(monkeypatch, when):
    ws = AsyncMock(spec=WebSocket)
    ws.client_state = ws.application_state = WebSocketState.CONNECTED
    ws.send_json.side_effect = AssertionError("Sent to a closed socket")
    client = Subscriber(Audience(1))
    client.signal({"orders"})

    async def identify(token, redis):
        if when == "identity":
            ws.client_state = WebSocketState.DISCONNECTED
        return client.audience, None

    monkeypatch.setattr(realtime, "identify", identify)
    if when == "batch":
        ws.client_state = WebSocketState.DISCONNECTED
    elif when == "server_close":
        ws.application_state = WebSocketState.DISCONNECTED

    await realtime.publish(ws, client, "test", None, None)
    ws.send_json.assert_not_awaited()
    ws.close.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("topic", ["orders", "staff-orders"])
async def test_order_burst_preserves_first_and_last_updates_and_does_not_delay_support(monkeypatch, topic):
    now = 100.0
    client = Subscriber(Audience(1))
    client.signal({topic})
    sent = []
    ws = AsyncMock(spec=WebSocket)
    ws.client_state = ws.application_state = WebSocketState.CONNECTED

    async def send(payload):
        sent.append((round(now, 2), payload["topics"]))
        if len(sent) == 1:
            client.signal({topic, "support"})
        elif len(sent) == 2:
            client.signal({topic})
        else:
            ws.client_state = WebSocketState.DISCONNECTED
            client.signal({"disconnect"})

    async def advance(seconds):
        nonlocal now
        now += seconds

    async def wait_for(awaitable, timeout):
        if awaitable.__name__ == "wait" and not client.changed.is_set():
            awaitable.close()
            await advance(timeout)
            raise TimeoutError
        return await awaitable

    ws.send_json = send
    identify = AsyncMock(return_value=(client.audience, None))
    monkeypatch.setattr(realtime, "identify", identify)
    monkeypatch.setattr(realtime, "time", SimpleNamespace(monotonic=lambda: now))
    monkeypatch.setattr(realtime, "asyncio", SimpleNamespace(wait_for=wait_for, sleep=advance))
    await asyncio.wait_for(realtime.publish(ws, client, "test", None, None), timeout=2)
    assert sent == [(100.25, [topic]), (100.5, ["support"]), (102.25, [topic])]
    assert identify.await_count == 3
