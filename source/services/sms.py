import asyncio
import logging
import re
from urllib.parse import urlparse

import aiohttp

from source.config.settings import settings
from source.errors.auth import PhoneNumberRejectedError, PhoneVerificationUnavailableError


logger = logging.getLogger(__name__)


def _provider_code(result: object) -> str:
    value = str(result.get("status_code")) if isinstance(result, dict) else ""
    return value if re.fullmatch(r"[0-9]{3}", value) else "invalid"


async def _post(url: str, data: dict[str, str], *, timeout: int) -> dict:
    limits = aiohttp.ClientTimeout(sock_connect=1.5)
    async with asyncio.timeout(timeout), aiohttp.ClientSession(timeout=limits) as client:
        # Reuse the DNS cache to rotate addresses. Never replay a submitted SMS.
        retries_left = 3
        while True:
            try:
                async with client.post(url, data=data, allow_redirects=False) as response:
                    response.raise_for_status()
                    return await response.json(content_type=None)
            except aiohttp.ConnectionTimeoutError:
                if not retries_left:
                    raise
                retries_left -= 1


class SmsService:
    def require_configured(self) -> None:
        if not settings.sms.enabled or not settings.sms.api_id:
            raise PhoneVerificationUnavailableError
        if (settings.run.production or settings.app.environment.lower() not in {"development", "test", "testing", "local"}) and urlparse(settings.sms.api_url).scheme != "https":
            raise PhoneVerificationUnavailableError

    async def _callcheck(self, action: str, **params: str) -> dict:
        self.require_configured()
        base = urlparse(settings.sms.api_url)._replace(path=f"/callcheck/{action}", query="", fragment="")
        try:
            result = await _post(base.geturl(), {
                "api_id": settings.sms.api_id, "json": "1", **params,
            }, timeout=6)
        except Exception as error:
            logger.warning("SMS.ru callcheck/%s failed: %s", action, type(error).__name__)
            raise PhoneVerificationUnavailableError from error
        code = _provider_code(result)
        if code != "100" or result.get("status") != "OK":
            logger.warning("SMS.ru callcheck/%s rejected: status_code=%s", action, code)
            if action == "add" and code == "202":
                raise PhoneNumberRejectedError("Неверный номер телефона. Проверьте цифры или укажите другой номер.")
            raise PhoneVerificationUnavailableError
        return result

    async def start_call(self, phone: str) -> tuple[str, str, str | None]:
        result = await self._callcheck("add", phone=phone.lstrip("+"))
        check_id = result.get("check_id")
        if not isinstance(check_id, str) or not re.fullmatch(r"[a-zA-Z0-9_-]{1,80}", check_id):
            raise PhoneVerificationUnavailableError

        def destination(field: str) -> str | None:
            number = result.get(field)
            if isinstance(number, str) and re.fullmatch(r"[+]?[1-9][0-9]{6,14}", number):
                return "+" + number.lstrip("+")
            return None

        primary = destination("call_phone")
        if primary is None:
            raise PhoneVerificationUnavailableError
        backup = destination("call_phone2")
        return check_id, primary, backup if backup != primary else None

    async def call_status(self, check_id: str) -> str:
        result = await self._callcheck("status", check_id=check_id)
        status = str(result.get("check_status"))
        if status not in {"400", "401", "402"}:
            raise PhoneVerificationUnavailableError
        return status

    async def send_code(self, *, phone: str, code: str) -> None:
        await self.send_message(phone=phone, message=f"Код подтверждения в магазине «Победа» — {code}")

    async def send_message(self, *, phone: str, message: str) -> None:
        self.require_configured()
        recipient = phone.lstrip("+")

        try:
            result = await _post(settings.sms.api_url, {
                "api_id": settings.sms.api_id, "to": recipient,
                "msg": message, "json": "1",
                **({"from": settings.sms.sender.strip()} if settings.sms.sender.strip() else {}),
            }, timeout=10)
            code = _provider_code(result)
            stage = "sms/send"
            if code == "100":
                deliveries = result.get("sms")
                delivery = deliveries.get(recipient) if isinstance(deliveries, dict) else None
                code = _provider_code(delivery)
                if code == "100" and delivery.get("sms_id"):
                    return
                stage = "recipient"
            logger.warning("SMS.ru %s rejected: status_code=%s", stage, code)
            if code == "202":
                raise PhoneNumberRejectedError("На этот номер нельзя отправить СМС. Проверьте номер или укажите другой.")
            raise PhoneVerificationUnavailableError
        except (PhoneNumberRejectedError, PhoneVerificationUnavailableError):
            raise
        except Exception as error:
            logger.warning("SMS.ru sms/send failed: %s", type(error).__name__)
            raise PhoneVerificationUnavailableError from error
