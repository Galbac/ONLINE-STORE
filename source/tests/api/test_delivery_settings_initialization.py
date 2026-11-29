import asyncio
import json
import os
from urllib.request import Request, urlopen
from uuid import uuid4

import pytest
import pytest_asyncio
import redis.asyncio as redis
from sqlalchemy import delete, func, select
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from source.db.models.delivery_settings import DeliverySettings
from source.db.models.store_settings import StoreSettings
from source.db.models.user import User
from source.db.models.choises.enum import UserRole
from source.repositories.delivery_settings import DeliverySettingsRepository
from source.repositories.settings import SettingsRepository
from source.services.admin_auth_cache import AdminAuthCacheService
from source.services.auth import AuthService
from source.services.delivery_cache import DeliveryCacheService
from source.services.redis import RedisService


@pytest_asyncio.fixture
async def defaults_database(request):
    url = os.environ.get("GROCERY_AUDIT_DEFAULTS_DATABASE_URL")
    if not url:
        pytest.skip("Requires a separately migrated, disposable defaults audit database")
    parsed = make_url(url)
    assert parsed.host in {"127.0.0.1", "localhost"} and parsed.port == 55449
    assert parsed.database == "grocery_audit_defaults_20261129"
    engine = create_async_engine(url)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    model = getattr(request, "param", DeliverySettings)
    assert model in {DeliverySettings, StoreSettings}
    async with factory() as session:
        rows = (await session.scalars(select(model))).all()
        snapshot = [{column.name: getattr(row, column.name) for column in model.__table__.columns} for row in rows]
        await session.execute(delete(model))
        await session.commit()
    try:
        yield factory
    finally:
        async with factory() as session:
            await session.execute(delete(model))
            if snapshot:
                await session.execute(model.__table__.insert(), snapshot)
            await session.commit()
        await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize("defaults_database,repository_type,settings_model", [
    (DeliverySettings, DeliverySettingsRepository, DeliverySettings),
    (StoreSettings, SettingsRepository, StoreSettings),
], indirect=["defaults_database"], ids=["delivery", "store"])
async def test_parallel_default_initialization_creates_one_settings_row(defaults_database, repository_type, settings_model):
    class DelayedRepository(repository_type):
        async def get(self, *, session):
            result = await super().get(session=session)
            if result is None:
                await asyncio.sleep(0.05)
            return result

    async def initialize():
        async with defaults_database() as session:
            settings, created = await DelayedRepository().get_or_create_default(session=session)
            await session.commit()
            return settings.id, created

    results = await asyncio.wait_for(asyncio.gather(*(initialize() for _ in range(10))), 10)
    assert len({identity for identity, _ in results}) == 1
    assert sum(created for _, created in results) == 1
    async with defaults_database() as session:
        assert await session.scalar(select(func.count()).select_from(settings_model)) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("entrypoint", ["/api/admin/delivery/settings", "/api/admin/settings"])
async def test_admin_default_initialization_invalidates_public_fallback(defaults_database, entrypoint):
    api = os.environ.get("GROCERY_AUDIT_DEFAULTS_API_URL")
    if not api:
        pytest.skip("Requires the API connected only to the disposable defaults database")
    assert api == "http://127.0.0.1:18025"
    redis_url = os.environ.get("GROCERY_AUDIT_DEFAULTS_REDIS_URL")
    assert redis_url == "redis://127.0.0.1:56389/12"
    client = redis.from_url(redis_url)
    user_id = None
    phone = "+7994" + str(uuid4().int % 10**7).zfill(7)

    def request(path, token=None, body=None):
        req = Request(api + path, data=json.dumps(body).encode() if body is not None else None,
            headers={"Content-Type": "application/json", **({"Authorization": "Bearer " + token} if token else {})})
        with urlopen(req, timeout=15) as response:
            assert response.status == 200
            return json.load(response)

    try:
        async with defaults_database() as session:
            user = User(name="Defaults initialization regression " + uuid4().hex,
                phone=phone, password_hash=AuthService().hash_password("StrongPassword123"), role=UserRole.ADMIN)
            session.add(user)
            await session.commit()
            user_id = user.id
        await client.delete("admin:delivery:settings", "admin:settings")
        await DeliveryCacheService().invalidate_options(redis_service=RedisService(client))
        fallback = await asyncio.to_thread(request, "/api/delivery/options")
        token = (await asyncio.to_thread(request, "/api/admin/auth/login", None,
            {"login": phone, "password": "StrongPassword123"}))["access_token"]
        await asyncio.to_thread(request, entrypoint, token)
        public = await asyncio.to_thread(request, "/api/delivery/options")
        async with defaults_database() as session:
            settings = await session.scalar(select(DeliverySettings))
            assert settings is not None
            assert public["pickup"].get("description") == settings.pickup_description
            assert public["delivery"].get("description") == settings.delivery_description
        assert fallback["pickup"]["has_pickup_points"] is False
    finally:
        if user_id is not None:
            async with defaults_database() as session:
                user = await session.get(User, user_id)
                assert user is None or user.name.startswith("Defaults initialization regression ")
                await session.execute(delete(User).where(User.id == user_id))
                await session.commit()
            await AdminAuthCacheService().invalidate_me(redis_service=RedisService(client), user_id=user_id)
        await client.delete("admin:delivery:settings", "admin:settings")
        await DeliveryCacheService().invalidate_options(redis_service=RedisService(client))
        await client.aclose()
