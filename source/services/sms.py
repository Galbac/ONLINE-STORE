import asyncio
import json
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
