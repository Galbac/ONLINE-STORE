from types import SimpleNamespace
from unittest.mock import AsyncMock

import aiohttp
import pytest

from source.config.settings import SmsSettings, settings
from source.errors.auth import PhoneNumberRejectedError, PhoneVerificationUnavailableError, PhoneOtpInvalidError
from source.services.sms import SmsService
from source.services.user import UserService


def test_sms_credentials_from_env_are_not_exported(monkeypatch):
    monkeypatch.setenv("SMS_ENABLED", "true")
    monkeypatch.setenv("SMS_RU_API_ID", "test-only")
    monkeypatch.delenv("SMS_STOCK_ALERTS_ENABLED", raising=False)
    config = SmsSettings(_env_file=None)
    assert config.enabled and config.api_id == "test-only"
    assert not config.stock_alerts_enabled
    assert "test-only" not in repr(config)
    assert "test-only" not in config.model_dump_json()


@pytest.fixture
def configured(monkeypatch):
    monkeypatch.setattr(settings.sms, "enabled", True)
    monkeypatch.setattr(settings.sms, "api_id", "test-only")
    monkeypatch.setattr(settings.app, "phone_otp_test_mode", False)


@pytest.mark.asyncio
@pytest.mark.parametrize("status,recipient_status", [(100,100),(100,207),(201,100)])
async def test_sms_checks_both_provider_and_recipient_status(monkeypatch, configured, status, recipient_status):
    async def send(url, data, *, timeout):
        assert data["api_id"] == "test-only"
        assert data["to"] == "79990000003"
        return {"status_code":status,"sms":{"79990000003":{"status_code":recipient_status,"sms_id":"test-1"}}}
    monkeypatch.setattr("source.services.sms._post", send)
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


@pytest.mark.asyncio
async def test_phone_call_requires_confirmed_provider_status(monkeypatch, configured):
    redis = AsyncMock()
    redis.incr.return_value = 1
    redis.set_if_not_exists.return_value = True
    user = SimpleNamespace(id=11, phone="+79990000003", is_active=True, is_deleted=False, is_phone_verified=False)
    provider = AsyncMock(side_effect=[
        {"check_id": "test-123", "call_phone": "78000000000", "call_phone2": "+78000000001"},
        {"check_status": 400}, {"check_status": 401},
    ])
    monkeypatch.setattr(SmsService, "_callcheck", provider)
    service = UserService()
    result = await service.send_phone_verification_otp(
        redis_service=redis, user=user, ip_address="127.0.0.1", method="call",
    )
    assert result.verification_method == "call"
    assert result.call_phone == "+78000000000"
    assert result.backup_call_phone == "+78000000001"
    redis.set.assert_awaited_once_with("phone_call:11:+79990000003", "test-123", ttl_seconds=300)
    redis.get.return_value = "test-123"
    session = AsyncMock()
    session.add = lambda obj: None
    monkeypatch.setattr(service, "_build_user_me_response", lambda obj: obj)
    params = dict(session=session, redis_service=redis, user_cache_service=AsyncMock(),
                  auth_cache_service=AsyncMock(), profile_cache_service=AsyncMock(), user=user, otp_code="call")
    with pytest.raises(PhoneOtpInvalidError):
        await service.verify_phone_otp(**params)
    assert not user.is_phone_verified
    await service.verify_phone_otp(**params)
    assert user.is_phone_verified
    redis.delete.assert_awaited_once_with("phone_call:11:+79990000003")


@pytest.mark.asyncio
@pytest.mark.parametrize("sender", ["", "Store"])
async def test_sms_sender_and_anonymous_rejection_log(monkeypatch, configured, caplog, sender):
    monkeypatch.setattr(settings.sms, "sender", sender)
    requests = []

    async def send(url, data, *, timeout):
        requests.append(data)
        result = {"status_code": 100, "sms": {"79990000003": {"status_code": 221, "sms_id": "test"}}}
        return result

    monkeypatch.setattr("source.services.sms._post", send)
    with pytest.raises(PhoneVerificationUnavailableError):
        await SmsService().send_code(phone="+79990000003", code="8542")
    assert requests[0].get("from") == (sender or None)
    assert "status_code=221" in caplog.text
    for secret in ("79990000003", "8542", "test-only"):
        assert secret not in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize("code", [202, "202"])
async def test_invalid_call_number_is_not_a_provider_outage(monkeypatch, configured, code):
    async def send(url, data, *, timeout):
        return {"status": "ERROR", "status_code": code}

    monkeypatch.setattr("source.services.sms._post", send)
    with pytest.raises(PhoneNumberRejectedError, match="Неверный номер телефона"):
        await SmsService().start_call("+79990000003")
    with pytest.raises(PhoneVerificationUnavailableError):
        await SmsService().call_status("test-check")


@pytest.mark.asyncio
@pytest.mark.parametrize("response", [
    {"status_code": 202},
    {"status_code": 100, "sms": {"79990000003": {"status_code": "202"}}},
])
async def test_invalid_sms_recipient_is_reported(monkeypatch, configured, response):
    async def send(url, data, *, timeout):
        return response

    monkeypatch.setattr("source.services.sms._post", send)
    with pytest.raises(PhoneNumberRejectedError, match="нельзя отправить СМС"):
        await SmsService().send_code(phone="+79990000003", code="8542")

@pytest.mark.asyncio
@pytest.mark.parametrize("error, expected_calls", [
    (aiohttp.ConnectionTimeoutError, 4),
    (aiohttp.SocketTimeoutError, 1),
    (aiohttp.ServerDisconnectedError, 1),
])
async def test_sms_only_retries_connect_timeouts(monkeypatch, configured, error, expected_calls):
    post = AsyncMock(side_effect=error)
    monkeypatch.setattr(aiohttp.ClientSession, "_request", post)
    with pytest.raises(PhoneVerificationUnavailableError):
        await SmsService().send_code(phone="+79990000003", code="8542")
    assert post.await_count == expected_calls
    assert all(call.kwargs["allow_redirects"] is False for call in post.await_args_list)


@pytest.mark.asyncio
@pytest.mark.parametrize("backup,expected", [
    (None, None), ("", None), ("+78000000000", None), ("+78000000001#123", None),
    (78000000001, None), ("78000000001", "+78000000001"),
])
async def test_call_backup_is_optional_validated_and_distinct(monkeypatch, backup, expected):
    data = {"check_id": "test-123", "call_phone": "78000000000"}
    if backup is not None:
        data["call_phone2"] = backup
    provider = AsyncMock(return_value=data)
    monkeypatch.setattr(SmsService, "_callcheck", provider)
    assert await SmsService().start_call("+79990000003") == ("test-123", "+78000000000", expected)
    provider.assert_awaited_once_with("add", phone="79990000003")
