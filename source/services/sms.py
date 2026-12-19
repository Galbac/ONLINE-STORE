import asyncio
import json
import logging
import re
from urllib.parse import urlencode, urlparse
from urllib.request import Request, urlopen

from source.config.settings import settings
from source.errors.auth import PhoneNumberRejectedError, PhoneVerificationUnavailableError


logger = logging.getLogger(__name__)


def _provider_code(result: object) -> str:
    value = str(result.get("status_code")) if isinstance(result, dict) else ""
    return value if re.fullmatch(r"[0-9]{3}", value) else "invalid"


class SmsService:
    def require_configured(self) -> None:
        if not settings.sms.enabled or not settings.sms.api_id:
            raise PhoneVerificationUnavailableError
        if (settings.run.production or settings.app.environment.lower() not in {"development", "test", "testing", "local"}) and urlparse(settings.sms.api_url).scheme != "https":
            raise PhoneVerificationUnavailableError

    async def _callcheck(self, action: str, **params: str) -> dict:
        self.require_configured()
        base = urlparse(settings.sms.api_url)._replace(path=f"/callcheck/{action}", query="", fragment="")
        request = Request(base.geturl(), data=urlencode({
            "api_id": settings.sms.api_id, "json": 1, **params,
        }).encode(), method="POST")

        def send() -> dict:
            with urlopen(request, timeout=6) as response:
                return json.load(response)

        try:
            result = await asyncio.to_thread(send)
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

    async def start_call(self, phone: str) -> tuple[str, str]:
        result = await self._callcheck("add", phone=phone.lstrip("+"))
        check_id, number = result.get("check_id"), result.get("call_phone")
        if not isinstance(check_id, str) or not re.fullmatch(r"[a-zA-Z0-9_-]{1,80}", check_id):
            raise PhoneVerificationUnavailableError
        if not isinstance(number, str) or not re.fullmatch(r"[+]?[1-9][0-9]{6,14}", number):
            raise PhoneVerificationUnavailableError
        return check_id, "+" + number.lstrip("+")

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

        def send() -> None:
            request = Request(settings.sms.api_url, data=urlencode({
                "api_id": settings.sms.api_id, "to": recipient,
                "msg": message, "json": "1",
                **({"from": settings.sms.sender.strip()} if settings.sms.sender.strip() else {}),
            }).encode(), method="POST")
            with urlopen(request, timeout=10) as response:
                result = json.load(response)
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

        try:
            await asyncio.to_thread(send)
        except (PhoneNumberRejectedError, PhoneVerificationUnavailableError):
            raise
        except Exception as error:
            logger.warning("SMS.ru sms/send failed: %s", type(error).__name__)
            raise PhoneVerificationUnavailableError from error
