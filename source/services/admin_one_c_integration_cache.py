from uuid import uuid4

from source.schemas.pydantic.one_c import AdminOneCLogsResponse, AdminOneCStatusResponse
from source.services.redis import RedisService


class AdminOneCIntegrationCacheService:
    _version_key = "admin:integration:1c:version"

    async def get_version(self, *, redis_service: RedisService) -> str:
        value = await redis_service.get(self._version_key)
        if isinstance(value, bytes):
            value = value.decode("utf-8")
        return str(value or "0")

    @classmethod
    async def invalidate_all(cls, *, redis_service: RedisService) -> None:
        await redis_service.set(cls._version_key, uuid4().hex)

    def _status_key(self, version: str) -> str:
        return f"admin:integration:1c:status:{version}"

    def _logs_key(self, *, query_hash: str) -> str:
        return f"admin:integration:1c:logs:{query_hash}"

    async def get_status(self, *, redis_service: RedisService, version: str) -> AdminOneCStatusResponse | None:
        cached_status = await redis_service.get(self._status_key(version))
        if cached_status is None:
            return None
        if isinstance(cached_status, bytes):
            cached_status = cached_status.decode("utf-8")
        return AdminOneCStatusResponse.model_validate_json(cached_status)

    async def set_status(
        self,
        *,
        redis_service: RedisService,
        version: str,
        response: AdminOneCStatusResponse,
        ttl_seconds: int,
    ) -> None:
        await redis_service.set(
            self._status_key(version),
            response.model_dump_json(),
            ttl_seconds=ttl_seconds,
        )

    async def get_logs(self, *, redis_service: RedisService, query_hash: str) -> AdminOneCLogsResponse | None:
        cached_logs = await redis_service.get(self._logs_key(query_hash=query_hash))
        if cached_logs is None:
            return None
        if isinstance(cached_logs, bytes):
            cached_logs = cached_logs.decode("utf-8")
        return AdminOneCLogsResponse.model_validate_json(cached_logs)

    async def set_logs(
        self,
        *,
        redis_service: RedisService,
        query_hash: str,
        response: AdminOneCLogsResponse,
        ttl_seconds: int,
    ) -> None:
        await redis_service.set(
            self._logs_key(query_hash=query_hash),
            response.model_dump_json(),
            ttl_seconds=ttl_seconds,
        )
