import asyncio
import json
import re
from urllib.parse import urlencode, urlparse
from urllib.request import Request, urlopen

from source.config.settings import settings
from source.errors.auth import PhoneVerificationUnavailableError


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
            raise PhoneVerificationUnavailableError from error
        if not isinstance(result, dict) or result.get("status") != "OK" or str(result.get("status_code")) != "100":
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
            }).encode(), method="POST")
            with urlopen(request, timeout=10) as response:
                result = json.load(response)
            if not isinstance(result, dict) or result.get("status_code") != 100:
                raise PhoneVerificationUnavailableError
            delivery = result.get("sms", {}).get(recipient, {})
            if delivery.get("status_code") != 100 or not delivery.get("sms_id"):
                raise PhoneVerificationUnavailableError

        try:
            await asyncio.to_thread(send)
        except Exception as error:
            raise PhoneVerificationUnavailableError from error
