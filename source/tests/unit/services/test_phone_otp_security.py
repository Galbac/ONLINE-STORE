from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from source.config.settings import settings
from source.errors.auth import PhoneOtpExpiredError, PhoneOtpInvalidError, PhoneVerificationUnavailableError
from source.services.sms import SmsService
from source.services.user import UserService


@pytest.mark.asyncio
@pytest.mark.parametrize('enabled,environment,production', [
    (False, 'development', False), (True, 'production', False),
    (True, 'prod', False), (True, 'development', True),
])
async def test_phone_otp_cannot_verify_without_real_delivery_in_production(
    monkeypatch, enabled, environment, production,
):
    monkeypatch.setattr(settings.sms, "enabled", False)
    monkeypatch.setattr(settings.sms, "api_id", "")
    monkeypatch.setattr(settings.app, 'phone_otp_test_mode', enabled)
    monkeypatch.setattr(settings.app, 'environment', environment)
    monkeypatch.setattr(settings.run, 'production', production)
    user = SimpleNamespace(id=1, phone='+79990000003', is_active=True, is_deleted=False)
    redis = AsyncMock()
    service = UserService()
    with pytest.raises(PhoneVerificationUnavailableError):
        await service.send_phone_verification_otp(redis_service=redis, user=user, ip_address='127.0.0.1')
    with pytest.raises(PhoneVerificationUnavailableError):
        await service.verify_phone_otp(
            session=AsyncMock(), redis_service=redis, user_cache_service=AsyncMock(),
            auth_cache_service=AsyncMock(), profile_cache_service=AsyncMock(), user=user, otp_code='1234',
        )
    redis.get.assert_not_called()
    redis.set.assert_not_called()


def test_phone_otp_test_mode_requires_explicit_development_opt_in(monkeypatch):
    monkeypatch.setattr(settings.app, 'phone_otp_test_mode', True)
    monkeypatch.setattr(settings.app, 'environment', 'test')
    monkeypatch.setattr(settings.run, 'production', False)
    UserService._require_phone_test_mode()


@pytest.mark.asyncio
@pytest.mark.parametrize("status,expected", [("400", PhoneOtpInvalidError), ("402", PhoneOtpExpiredError), ("401", None)])
async def test_call_requires_confirmation_for_current_number(monkeypatch, status, expected):
    service, redis = UserService(), AsyncMock()
    user = SimpleNamespace(id=1, phone="+79990000003", is_active=True, is_deleted=False, is_phone_verified=False)
    redis.get.return_value = b"check-123"
    redis.set_if_not_exists.return_value = True
    monkeypatch.setattr(service, "_require_phone_delivery", lambda: None)
    monkeypatch.setattr(service, "_build_user_me_response", lambda user: user)
    call_status = AsyncMock(return_value=status)
    monkeypatch.setattr(SmsService, "call_status", call_status)
    session = AsyncMock()
    session.add = lambda _: None
    verify = service.verify_phone_otp(
        session=session, redis_service=redis, user_cache_service=AsyncMock(),
        auth_cache_service=AsyncMock(), profile_cache_service=AsyncMock(), user=user, otp_code="call",
    )
    if expected:
        with pytest.raises(expected):
            await verify
        assert not user.is_phone_verified
    else:
        await verify
        assert user.is_phone_verified
        redis.delete.assert_awaited_once_with("phone_call:1:+79990000003")
    redis.get.assert_awaited_once_with("phone_call:1:+79990000003")
    call_status.assert_awaited_once_with("check-123")


@pytest.mark.asyncio
@pytest.mark.parametrize("result,expected", [(-1, PhoneOtpInvalidError), (0, PhoneOtpExpiredError), (-2, PhoneOtpExpiredError)])
async def test_phone_verification_requires_a_new_code_after_exhaustion(monkeypatch, result, expected):
    service, redis = UserService(), AsyncMock()
    user = SimpleNamespace(id=1, phone="+79990000003", is_active=True, is_deleted=False, is_phone_verified=False)
    monkeypatch.setattr(service, "_require_phone_delivery", lambda: None)
    redis.verify_otp.return_value = result
    with pytest.raises(expected):
        await service.verify_phone_otp(
            session=AsyncMock(), redis_service=redis, user_cache_service=AsyncMock(),
            auth_cache_service=AsyncMock(), profile_cache_service=AsyncMock(), user=user, otp_code="1234",
        )
    assert not user.is_phone_verified
