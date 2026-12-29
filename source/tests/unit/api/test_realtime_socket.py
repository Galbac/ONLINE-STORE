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
