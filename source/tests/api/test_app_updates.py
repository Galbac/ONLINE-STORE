import os
from uuid import uuid4

import pytest
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from source.config.settings import settings
from source.db.models.user import User
from source.schemas.pydantic.app_update import Policy, Report, UpdateRequest
from source.services.app_update import overview, record_installation, save_release


@pytest.mark.asyncio
async def test_revision_isolation_and_metrics():
    if not os.environ.get("GROCERY_APP_UPDATE_TEST_DB"):
        pytest.skip("Requires a dedicated, migrated local PostgreSQL database")
    url = make_url(str(settings.db.url))
    assert url.host in {"127.0.0.1", "localhost"} and url.database.startswith("pob_update_")
    engine = create_async_engine(url)
    try:
        async with AsyncSession(engine) as session:
            admin = User(name="QA", phone=f"+7999{uuid4().int % 10**7:07d}")
            session.add(admin)
            await session.flush()
            save = UpdateRequest(revision=0, policy=Policy())
            assert await save_release(session, "rustore", save, admin)
            assert not await save_release(session, "rustore", save, admin)
            assert await save_release(session, "rustore", UpdateRequest(revision=1, policy=Policy()), admin)
            device = uuid4()
            for installation, build, click in [(device, 6, False), (device, 6, True), (device, 9, False), (uuid4(), 9, False)]:
                report = Report(installation=installation, build=build, version="0.1.0", click=click)
                await record_installation(session, "rustore", report, admin.id)
            channels = {item.store: item for item in (await overview(session)).items}
            assert channels["google_play"].revision == 0 and not channels["app_store"].stats
            assert channels["rustore"].revision == 2
            row, = channels["rustore"].stats
            assert (row.installations, row.users, row.upgraded, row.clicks) == (2, 1, 1, 1)
            await session.rollback()
    finally:
        await engine.dispose()
