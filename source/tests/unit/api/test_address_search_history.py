from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from source.api.api_v1.views.address_search import search_history
from source.schemas.pydantic.address_search import SearchPreferences


@pytest.mark.asyncio
async def test_history_uses_saved_previous_settings_and_handles_older_logs():
    repo = AsyncMock()
    old = SearchPreferences()
    new = old.model_copy(deep=True)
    new.website.automatic = False
    latest = new.model_copy(deep=True)
    latest.admin.automatic = False

    def log(pk, details):
        return SimpleNamespace(id=pk, created_date=datetime.now(timezone.utc),
                               login="admin", details=details, ip_address="127.0.0.1")

    repo.address_search_changes.return_value = [
        log(7, {**latest.model_dump(), "previous": new.model_dump()}),
        log(5, new.model_dump()), log(3, old.model_dump()),
    ]
    get_history = getattr(search_history, "__dishka_orig_func__", search_history)
    session = object()
    entries = await get_history(session=session, logs=repo, before=10, limit=2, user=None)
    repo.address_search_changes.assert_awaited_once_with(session=session, before=10, limit=3)
    assert [(item.previous, item.current) for item in entries] == [(new, latest), (old, new)]
    assert all("ip_address" not in item.model_dump() for item in entries)
