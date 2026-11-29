from uuid import uuid4

from source.schemas.pydantic.notifications import NotificationListResponse
from source.services.redis import RedisService


class NotificationCacheService:
    def _key(self, *, user_id: int, query_hash: str, version: str) -> str:
        return f"notifications:{user_id}:v2:{version}:{query_hash}"

    async def get_version(self, *, redis_service: RedisService, user_id: int) -> str:
        version = await redis_service.get(f"notifications:version:{user_id}")
        if isinstance(version, bytes):
            version = version.decode("utf-8")
        return str(version or "0")

    async def get(
        self,
        *,
        redis_service: RedisService,
        user_id: int,
        query_hash: str,
        version: str | None = None,
    ) -> NotificationListResponse | None:
        if version is None:
            version = await self.get_version(redis_service=redis_service, user_id=user_id)
        cached = await redis_service.get(self._key(user_id=user_id, query_hash=query_hash, version=version))
        if cached is None:
            return None
        if isinstance(cached, bytes):
            cached = cached.decode("utf-8")
        return NotificationListResponse.model_validate_json(cached)

    async def set(
        self,
        *,
        redis_service: RedisService,
        user_id: int,
        query_hash: str,
        response: NotificationListResponse,
        ttl_seconds: int,
        version: str | None = None,
    ) -> None:
        if version is None:
            version = await self.get_version(redis_service=redis_service, user_id=user_id)
        await redis_service.set(
            self._key(user_id=user_id, query_hash=query_hash, version=version),
            response.model_dump_json(),
            ttl_seconds=ttl_seconds,
        )

    async def invalidate_user(self, *, redis_service: RedisService, user_id: int) -> None:
        await redis_service.set(f"notifications:version:{user_id}", uuid4().hex)
        await redis_service.delete_by_pattern(f"notifications:{user_id}:*")
