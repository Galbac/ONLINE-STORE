import asyncio
import os
from uuid import uuid4

import pytest
import pytest_asyncio
import redis.asyncio as redis
from urllib.parse import urlparse

from source.config.settings import settings
from source.errors.auth import PasswordResetRateLimitExceededError, RegisterOtpExpiredError, RegisterOtpInvalidError, RegisterOtpMaxAttemptsError
from source.errors.notification import NotificationSendError
from source.repositories.settings import SettingsRepository
from source.schemas.pydantic.auth import SendRegisterOtpRequest
from source.services.auth import AuthService
from source.services.redis import RedisService
from source.tests.api.test_profile_address_concurrency import address_database


@pytest_asyncio.fixture
async def otp_state(monkeypatch):
    url = os.environ.get("GROCERY_AUDIT_OTP_REDIS_URL")
    if not url:
        pytest.skip("Requires an isolated local OTP Redis database")
    parsed = urlparse(url)
    assert parsed.hostname in {"127.0.0.1", "localhost"} and parsed.port == 56389 and parsed.path == "/13"
    client = redis.from_url(url)
    suffix = uuid4().hex
    email, ip = f"otp-lifecycle-{suffix}@example.com", f"otp-lifecycle-{suffix}"
    monkeypatch.setattr(settings.register_otp, "rate_limit_window_seconds", 7)
    monkeypatch.setattr(settings.register_otp, "otp_ttl_seconds", 90)
    monkeypatch.setattr(settings.register_otp, "rate_limit_by_email", 5)
    monkeypatch.setattr(settings.register_otp, "rate_limit_by_ip", 100)
    try:
        yield client, RedisService(client), email, ip
    finally:
        await client.delete(f"register_otp:code:{email}", f"register_otp:attempts:{email}",
            f"register_otp:rate:email:{email}", f"register_otp:rate:ip:{ip}")
        await client.aclose()


async def send(factory, store, email, ip, delivery):
    async with factory() as session:
        config = await SettingsRepository().get(session=session)
        # Exercise the legacy flow without locking the settings row across parallel sends.
        with session.no_autoflush:
            if config is not None:
                config.customer_auth = None
                config.registration_verification_methods = ["email"]
            return await AuthService().send_register_otp(session=session, redis_service=store,
                email_service=delivery, data=SendRegisterOtpRequest(email=email), ip_address=ip)


@pytest.mark.asyncio
@pytest.mark.parametrize("same_code", [False, True])
async def test_delayed_delivery_failure_cannot_delete_a_newer_delivered_code(address_database, otp_state, monkeypatch, same_code):
    factory, _ = address_database
    client, store, email, ip = otp_state
    values = iter([1234, 1234 if same_code else 4567])
    monkeypatch.setattr("source.services.auth.randbelow", lambda _: next(values))
    started, release = asyncio.Event(), asyncio.Event()
    class Delivery:
        calls = 0
        async def send_register_otp_email(self, **kwargs):
            self.calls += 1
            if self.calls == 1:
                started.set()
                await release.wait()
                raise NotificationSendError("Delayed test delivery failure")
            self.delivered = kwargs["code"]
    delivery = Delivery()
    first = asyncio.create_task(send(factory, store, email, ip, delivery))
    try:
        await asyncio.wait_for(started.wait(), 5)
        await send(factory, store, email, ip, delivery)
        release.set()
        with pytest.raises(NotificationSendError):
            await first
        assert await client.get(f"register_otp:code:{email}") == delivery.delivered.encode()
        assert await client.get(f"register_otp:attempts:{email}") == b"0"
        await AuthService().verify_register_otp(redis_service=store, email=email, otp_code=delivery.delivered)
    finally:
        release.set()
        await asyncio.gather(first, return_exceptions=True)


@pytest.mark.asyncio
async def test_failed_resend_keeps_the_previous_delivered_code(address_database, otp_state):
    factory, _ = address_database
    client, store, email, ip = otp_state
    class Delivery:
        async def send_register_otp_email(self, **kwargs):
            self.code = kwargs["code"]
    delivery = Delivery()
    await send(factory, store, email, ip, delivery)
    old = await client.get(f"register_otp:code:{email}")
    class FailedDelivery:
        async def send_register_otp_email(self, **kwargs):
            raise NotificationSendError("Rejected test resend")
    with pytest.raises(NotificationSendError):
        await send(factory, store, email, ip, FailedDelivery())
    assert await client.get(f"register_otp:code:{email}") == old
    await AuthService().verify_register_otp(redis_service=store, email=email, otp_code=old.decode())


@pytest.mark.asyncio
async def test_registration_rate_limits_use_their_configured_window(address_database, otp_state):
    factory, _ = address_database
    client, store, email, ip = otp_state
    class Delivery:
        async def send_register_otp_email(self, **kwargs):
            pass
    await send(factory, store, email, ip, Delivery())
    for key in [f"register_otp:rate:email:{email}", f"register_otp:rate:ip:{ip}"]:
        assert 0 < await client.ttl(key) <= 7


@pytest.mark.asyncio
@pytest.mark.parametrize("limit_kind", ["email", "ip"])
async def test_parallel_registration_send_enforces_the_email_limit(address_database, otp_state, monkeypatch, limit_kind):
    factory, _ = address_database
    client, store, email, ip = otp_state
    monkeypatch.setattr(settings.register_otp, "rate_limit_by_" + limit_kind, 2)
    class Delivery:
        sent = []
        async def send_register_otp_email(self, **kwargs):
            self.sent.append(kwargs["code"])
    delivery = Delivery()
    results = await asyncio.gather(*[send(factory, store, email, ip, delivery) for _ in range(5)], return_exceptions=True)
    assert sum(not isinstance(result, Exception) for result in results) == 2
    assert sum(isinstance(result, PasswordResetRateLimitExceededError) for result in results) == 3
    assert len(delivery.sent) == 2
    assert (await client.get(f"register_otp:code:{email}")).decode() in delivery.sent


@pytest.mark.asyncio
async def test_registration_code_can_only_be_consumed_once_under_concurrency(otp_state):
    client, store, email, _ = otp_state
    await client.set(f"register_otp:code:{email}", "4321", ex=90)
    await client.set(f"register_otp:attempts:{email}", "0", ex=90)
    results = await asyncio.gather(*[
        AuthService().verify_register_otp(redis_service=store, email=email, otp_code="4321") for _ in range(2)
    ], return_exceptions=True)
    assert sum(result is None for result in results) == 1
    assert sum(isinstance(result, RegisterOtpExpiredError) for result in results) == 1


@pytest.mark.asyncio
async def test_parallel_wrong_codes_do_not_bypass_the_attempt_limit(otp_state):
    client, store, email, _ = otp_state
    await client.set(f"register_otp:code:{email}", "4321", ex=90)
    await client.set(f"register_otp:attempts:{email}", "0", ex=90)
    results = await asyncio.gather(*[
        AuthService().verify_register_otp(redis_service=store, email=email, otp_code="1234") for _ in range(12)
    ], return_exceptions=True)
    assert sum(isinstance(result, RegisterOtpInvalidError) for result in results) == 4
    assert sum(isinstance(result, RegisterOtpMaxAttemptsError) for result in results) == 8
    assert 0 < await client.ttl(f"register_otp:attempts:{email}") <= 90
    with pytest.raises(RegisterOtpMaxAttemptsError):
        await AuthService().verify_register_otp(redis_service=store, email=email, otp_code="4321")
    assert await client.get(f"register_otp:code:{email}") is None


@pytest.mark.asyncio
@pytest.mark.parametrize("method", ["email", "sms", "call"])
async def test_selected_registration_method_is_enforced_and_single_use(
    address_database, otp_state, monkeypatch, method,
):
    from unittest.mock import AsyncMock

    from source.schemas.pydantic.auth import UserRegisterRequest
    from source.services.sms import SmsService

    factory, _ = address_database
    client, store, email, ip = otp_state
    phone = f"+7995{uuid4().int % 10**7:07d}"
    delivery = AsyncMock()
    sms = AsyncMock()
    start = AsyncMock(return_value=("check-id", "+78000000000", "+78000000001"))
    status = AsyncMock(side_effect=["400", "401"])
    monkeypatch.setattr(SmsService, "send_code", sms)
    monkeypatch.setattr(SmsService, "start_call", start)
    monkeypatch.setattr(SmsService, "call_status", status)
    service = AuthService()
    contact = dict(email=email, phone=phone)
    async with factory() as session:
        config, _ = await SettingsRepository().get_or_create_default(session=session)
        config.customer_auth = None
        config.registration_verification_methods = [method]
        other = "sms" if method == "email" else "email"
        kwargs = dict(session=session, redis_service=store, email_service=delivery, ip_address=ip)
        with pytest.raises(RegisterOtpInvalidError, match="отключён"):
            await service.send_register_otp(**kwargs, data=SendRegisterOtpRequest(**contact, verification_method=other))
        challenge = await service.send_register_otp(
            **kwargs, data=SendRegisterOtpRequest(**contact, verification_method=method),
        )
        assert challenge.verification_method == method
        assert delivery.send_register_otp_email.await_count == int(method == "email")
        assert sms.await_count == int(method == "sms")
        assert start.await_count == int(method == "call")
        if method == "call":
            assert challenge.call_phone == "+78000000000"
            assert challenge.backup_call_phone == "+78000000001"
            code = "call"
        else:
            sender = delivery.send_register_otp_email if method == "email" else sms
            code = sender.await_args.kwargs["code"]
        body = UserRegisterRequest(
            **contact, verification_method=method, name="Тест", password="Test1" + uuid4().hex,
            otp_code=code, challenge_id=challenge.challenge_id,
        )
        async def register(data):
            return await service.register_user(session=session, redis_service=store, data=data)

        config.registration_verification_methods = [other]
        with pytest.raises(RegisterOtpInvalidError, match="отключён"):
            await register(body)
        config.registration_verification_methods = [method]
        if method != "email":
            with pytest.raises(RegisterOtpExpiredError):
                await register(body.model_copy(update={"phone": "+79940000000"}))
        if method == "call":
            with pytest.raises(RegisterOtpExpiredError):
                await register(body.model_copy(update={"challenge_id": uuid4().hex}))
            status.assert_not_awaited()
            with pytest.raises(RegisterOtpInvalidError, match="пока не получен"):
                await register(body)
            await client.delete(f"register_otp:call:{phone}:{email}:poll")
            assert await service.registration_call_confirmed(store, body)
            assert await service.registration_call_confirmed(store, body)
            assert status.await_count == 2
        result = await register(body)
        from source.db.models.user import User
        user = await session.get(User, result.id)
        assert user.is_phone_verified is (method != "email")
        assert (user.phone_verified_at is not None) is (method != "email")
        await session.delete(user)
        await session.flush()
        with pytest.raises(RegisterOtpExpiredError):
            await register(body)
        await session.rollback()
    await client.delete(f"register_otp:rate:phone:{phone.lstrip('+')}", f"register_otp:call:{phone}:{email}:poll")
