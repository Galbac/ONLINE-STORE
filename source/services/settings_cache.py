from pydantic import ValidationError

from source.schemas.pydantic.settings import AdminSettingsResponse
from source.services.redis import RedisService


class SettingsCacheService:
    _admin_settings_key = "admin:settings"
    _public_settings_key = "public:settings"

    async def get_admin_settings(self, *, redis_service: RedisService) -> AdminSettingsResponse | None:
        cached_settings = await redis_service.get(self._admin_settings_key)
        if cached_settings is None:
            return None
        try:
            response = AdminSettingsResponse.model_validate_json(cached_settings)
        except ValidationError:
            return None
        # Rebuild older entries that contained payment credentials.
        flags = {
            "mobile_home", "promo_codes_enabled", "loyalty_program_enabled", "customer_auth",
            "robokassa_password_1_configured", "robokassa_password_2_configured", "yookassa_secret_key_configured",
        }
        if not flags.issubset(response.model_fields_set):
            return None
        return response

    async def set_admin_settings(
        self,
        *,
        redis_service: RedisService,
        response: AdminSettingsResponse,
        ttl_seconds: int,
    ) -> None:
        await redis_service.set(
            self._admin_settings_key,
            response.model_dump_json(),
            ttl_seconds=ttl_seconds,
        )

    async def invalidate_admin_settings(self, *, redis_service: RedisService) -> None:
        await redis_service.delete(self._admin_settings_key)

    async def invalidate_public_settings(self, *, redis_service: RedisService) -> None:
        await redis_service.delete(self._public_settings_key)

    async def invalidate_settings(self, *, redis_service: RedisService) -> None:
        await self.invalidate_admin_settings(redis_service=redis_service)
        await self.invalidate_public_settings(redis_service=redis_service)
