import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from main import app
from source.api.dependencies import get_current_user
from source.db.models.choises.enum import UserRole
from source.services.health import HealthService


async def get_summary():
    messages = []
    requests = asyncio.Queue()
    requests.put_nowait({"type": "http.request", "body": b"", "more_body": False})

    async def send(message):
        messages.append(message)

    scope = {
        "type": "http", "http_version": "1.1", "scheme": "http", "method": "GET",
        "path": "/api/admin/system/health", "headers": [(b"host", b"localhost")],
        "query_string": b"", "client": ("127.0.0.1", 1234), "server": ("localhost", 80),
    }
    async with asyncio.timeout(5):
        await app(scope, requests.get, send)
    return messages[0]["status"], dict(messages[0]["headers"]), b"".join(m["body"] for m in messages[1:])


@pytest.mark.asyncio
async def test_system_health_requires_settings_access_and_disables_caching(monkeypatch):
    report = {service: {"status": "ok"} for service in ("database", "redis", "storage", "one_c")}
    probe = AsyncMock(return_value=report)
    monkeypatch.setattr(HealthService, "summary", probe)
    assert (await get_summary())[0] == 401
    user = SimpleNamespace(id=1, role=UserRole.MANAGER)
    monkeypatch.setitem(app.dependency_overrides, get_current_user, lambda: user)
    assert (await get_summary())[0] == 403
    probe.assert_not_awaited()
    user.role = UserRole.ADMIN
    status, headers, body = await get_summary()
    assert status == 200
    assert json.loads(body) == report
    assert b"no-store" in headers[b"cache-control"]
    probe.assert_awaited_once()
