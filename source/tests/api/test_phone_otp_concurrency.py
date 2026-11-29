import asyncio
import os
from unittest.mock import AsyncMock
from urllib.parse import urlparse
from uuid import uuid4

import pytest
import pytest_asyncio
import redis.asyncio as redis

from source.config.settings import settings
from source.db.models.user import User
from source.errors.auth import PhoneOtpExpiredError, PhoneOtpInvalidError, PhoneOtpRateLimitError
from source.repositories.user import UserRepository
from source.schemas.pydantic.user import UserMeUpdateRequest
from source.services.redis import RedisService
from source.services.sms import SmsService
from source.services.user import UserService
from source.tests.api.test_profile_address_concurrency import address_database


@pytest_asyncio.fixture
async def phone_state(address_database, monkeypatch):
    url = os.environ.get("GROCERY_AUDIT_OTP_REDIS_URL")
    if not url:
        pytest.skip("Requires isolated local OTP Redis13")
    parsed = urlparse(url)
    assert parsed.hostname in {"127.0.0.1", "localhost"} and parsed.port == 56389 and parsed.path == "/13"
    factory, user_id = address_database
    client = redis.from_url(url)
    async with factory() as session:
        user = await session.get(User, user_id)
        original = user.phone
    phones = [original, "+7994" + str(uuid4().int % 10**7).zfill(7)]
    monkeypatch.setattr(settings.sms, "enabled", True)
    monkeypatch.setattr(settings.sms, "api_id", "test-only")
    monkeypatch.setattr(settings.app, "phone_otp_test_mode", False)
    delivered = []
    async def send(self, **data):
        delivered.append(data)
    monkeypatch.setattr(SmsService, "send_code", send)
    try:
        yield factory, user_id, client, RedisService(client), phones, delivered
    finally:
        for phone in phones:
            await client.delete(f"phone_otp:code:{phone}", f"phone_otp:attempts:{phone}", f"phone_otp:rate:{phone}")
        await client.aclose()


def caches():
    return {"user_cache_service": AsyncMock(), "auth_cache_service": AsyncMock(), "profile_cache_service": AsyncMock()}


async def verify(session, user, store):
    return await UserService().verify_phone_otp(session=session, redis_service=store, user=user, otp_code="4321", **caches())


async def change_phone(session, user_id, store, phone):
    return await UserService().update_current_user_profile(session=session, redis_service=store,
        user_id=user_id, data=UserMeUpdateRequest(phone=phone), user_repository=UserRepository(), **caches())


@pytest.mark.asyncio
async def test_parallel_phone_sends_cannot_bypass_three_per_minute(phone_state):
    factory, user_id, client, store, phones, delivered = phone_state
    async with factory() as session:
        user = await session.get(User, user_id)
    results = await asyncio.gather(*[
        UserService().send_phone_verification_otp(redis_service=store, user=user, ip_address="127.0.0.1") for _ in range(10)
    ], return_exceptions=True)
    assert sum(not isinstance(result, Exception) for result in results) == 3
    assert sum(isinstance(result, PhoneOtpRateLimitError) for result in results) == 7
    assert len(delivered) == 3
    assert 0 < await client.ttl(f"phone_otp:rate:{phones[0]}") <= 60


@pytest.mark.asyncio
async def test_parallel_phone_verification_consumes_code_once(phone_state):
    factory, user_id, client, store, phones, _ = phone_state
    await client.set(f"phone_otp:code:{phones[0]}", "4321", ex=90)
    barrier = asyncio.Barrier(2)
    async def run():
        async with factory() as session:
            user = await session.get(User, user_id)
            await barrier.wait()
            result = await verify(session, user, store)
            await session.commit()
            return result
    results = await asyncio.gather(run(), run(), return_exceptions=True)
    assert sum(not isinstance(result, Exception) for result in results) == 1
    assert sum(isinstance(result, PhoneOtpExpiredError) for result in results) == 1


@pytest.mark.asyncio
async def test_old_identity_cannot_verify_a_new_phone_with_old_code(phone_state):
    factory, user_id, client, store, phones, _ = phone_state
    await client.set(f"phone_otp:code:{phones[0]}", "4321", ex=90)
    async with factory() as stale_session:
        user = await stale_session.get(User, user_id)
        async with factory() as updater:
            await change_phone(updater, user_id, store, phones[1])
            await updater.commit()
        with pytest.raises(PhoneOtpExpiredError):
            await verify(stale_session, user, store)
            await stale_session.commit()
    async with factory() as session:
        stored = await session.get(User, user_id)
        assert stored.phone == phones[1] and not stored.is_phone_verified and stored.phone_verified_at is None


@pytest.mark.asyncio
async def test_pending_phone_change_resets_a_just_completed_verification(phone_state):
    factory, user_id, client, store, phones, _ = phone_state
    await client.set(f"phone_otp:code:{phones[0]}", "4321", ex=90)
    async with factory() as stale_session:
        stale_user = await stale_session.get(User, user_id)
        assert not stale_user.is_phone_verified
        async with factory() as verifier:
            user = await verifier.get(User, user_id)
            await verify(verifier, user, store)
            await verifier.commit()
        await change_phone(stale_session, user_id, store, phones[1])
        await stale_session.commit()
    async with factory() as session:
        stored = await session.get(User, user_id)
        assert stored.phone == phones[1] and not stored.is_phone_verified and stored.phone_verified_at is None


@pytest.mark.asyncio
async def test_fifth_wrong_phone_code_invalidates_it_without_verifying_user(phone_state):
    factory, user_id, client, store, phones, _ = phone_state
    await client.set(f"phone_otp:code:{phones[0]}", "9876", ex=90)
    for _ in range(5):
        async with factory() as session:
            user = await session.get(User, user_id)
            with pytest.raises(PhoneOtpInvalidError):
                await verify(session, user, store)
    assert await client.get(f"phone_otp:code:{phones[0]}") is None
    async with factory() as session:
        user = await session.get(User, user_id)
        assert not user.is_phone_verified
        with pytest.raises(PhoneOtpExpiredError):
            await verify(session, user, store)
