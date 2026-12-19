from pydantic import ValidationError
from redis.exceptions import RedisError

from source.config.logging import logger
from source.schemas.pydantic.health import HealthOneCResponse
from source.services.redis import RedisService


class HealthCacheService:
    _one_c_key = "health:1c"

    async def get_1c_status(self, *, redis_service: RedisService) -> HealthOneCResponse | None:
        try:
            cached_status = await redis_service.get(self._one_c_key)
            if cached_status is None:
                return None
            return HealthOneCResponse.model_validate_json(cached_status)
        except (RedisError, OSError, ValidationError) as error:
            logger.warning("Failed to read 1C health cache: %s", type(error).__name__)
            return None

    async def set_1c_status(
        self,
        *,
        redis_service: RedisService,
        response: HealthOneCResponse,
        ttl_seconds: int,
    ) -> None:
        try:
            await redis_service.set(
                self._one_c_key,
                response.model_dump_json(),
                ttl_seconds=ttl_seconds,
            )
        except (RedisError, OSError) as error:
            logger.warning("Failed to write 1C health cache: %s", type(error).__name__)
