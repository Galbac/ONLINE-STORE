import json
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from source.config.settings import settings
from source.errors.auth import PhoneVerificationUnavailableError, PhoneOtpInvalidError
from source.services.sms import SmsService
from source.services.user import UserService


@pytest.fixture
def configured(monkeypatch):
    monkeypatch.setattr(settings.sms, "enabled", True)
    monkeypatch.setattr(settings.sms, "api_id", "test-only")
    monkeypatch.setattr(settings.app, "phone_otp_test_mode", False)


@pytest.mark.asyncio
@pytest.mark.parametrize("status,recipient_status", [(100,100),(100,207),(201,100)])
async def test_sms_checks_both_provider_and_recipient_status(monkeypatch, configured, status, recipient_status):
    def send(request, timeout):
        assert b"api_id=test-only" in request.data
        assert b"to=79990000003" in request.data
        return BytesIO(json.dumps({"status_code":status,"sms":{"79990000003":{"status_code":recipient_status,"sms_id":"test-1"}}}).encode())
    monkeypatch.setattr("source.services.sms.urlopen", send)
    if (status,recipient_status)==(100,100):
        await SmsService().send_code(phone="+79990000003",code="8542")
    else:
        with pytest.raises(PhoneVerificationUnavailableError): await SmsService().send_code(phone="+79990000003",code="8542")


@pytest.mark.asyncio
async def test_failed_delivery_never_stores_otp(monkeypatch, configured):
    monkeypatch.setattr(SmsService, "send_code", AsyncMock(side_effect=PhoneVerificationUnavailableError))
    redis=AsyncMock(); redis.incr.return_value=1
    user=SimpleNamespace(phone="+79990000003",is_active=True,is_deleted=False)
    with pytest.raises(PhoneVerificationUnavailableError): await UserService().send_phone_verification_otp(redis_service=redis,user=user,ip_address="127.0.0.1")
    redis.set_many.assert_not_awaited()


@pytest.mark.asyncio
async def test_real_sms_otp_is_random_and_matches_stored_code(monkeypatch, configured):
    send=AsyncMock(); monkeypatch.setattr(SmsService,"send_code",send)
    monkeypatch.setattr("source.services.user.secrets.randbelow",lambda n:9876)
    redis=AsyncMock();redis.incr.return_value=1
    user=SimpleNamespace(phone="+79990000003",is_active=True,is_deleted=False)
    await UserService().send_phone_verification_otp(redis_service=redis,user=user,ip_address="127.0.0.1")
    send.assert_awaited_once_with(phone=user.phone,code="9876")
    redis.set_many.assert_awaited_once_with({"phone_otp:code:"+user.phone:"9876", "phone_otp:attempts:"+user.phone:"0"}, ttl_seconds=300)


@pytest.mark.asyncio
@pytest.mark.parametrize("code", ["0000", "١٢٣٤", "код!"])
async def test_five_wrong_codes_invalidate_otp(configured, code):
    redis=AsyncMock();redis.verify_otp.return_value=-1
    user=SimpleNamespace(phone="+79990000003",is_active=True,is_deleted=False)
    with pytest.raises(PhoneOtpInvalidError): await UserService().verify_phone_otp(session=AsyncMock(),redis_service=redis,user_cache_service=AsyncMock(),auth_cache_service=AsyncMock(),profile_cache_service=AsyncMock(),user=user,otp_code=code)
    redis.verify_otp.assert_awaited_once_with(code_key="phone_otp:code:"+user.phone, attempts_key="phone_otp:attempts:"+user.phone, code=code, max_attempts=5, invalidate_at_limit=True)
