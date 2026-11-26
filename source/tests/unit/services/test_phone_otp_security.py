from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from source.config.settings import settings
from source.errors.auth import PhoneVerificationUnavailableError
from source.services.user import UserService


@pytest.mark.asyncio
@pytest.mark.parametrize('enabled,environment,production', [
    (False, 'development', False), (True, 'production', False),
    (True, 'prod', False), (True, 'development', True),
])
async def test_phone_otp_cannot_verify_without_real_delivery_in_production(
    monkeypatch, enabled, environment, production,
):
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
