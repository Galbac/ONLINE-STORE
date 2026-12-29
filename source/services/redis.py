from __future__ import annotations

from typing import Any

import redis.asyncio as aioredis


class RedisService:
    def __init__(self, redis_client: aioredis.Redis) -> None:
        self._redis = redis_client

    async def get(self, key: str) -> Any:
        return await self._redis.get(key)

    async def mget(self, *keys: str) -> list[Any]:
        return await self._redis.mget(keys)

    async def set(self, key: str, value: str, *, ttl_seconds: int | None = None, ex: int | None = None) -> None:
        expire_time = ttl_seconds if ttl_seconds is not None else ex
        if expire_time == 0:
            await self.delete(key)
            return
        await self._redis.set(key, value, ex=expire_time)

    async def set_if_not_exists(self, key: str, value: str, *, ttl_seconds: int | None = None) -> bool:
        return bool(await self._redis.set(key, value, ex=ttl_seconds, nx=True))

    async def set_many(self, values: dict[str, str], *, ttl_seconds: int) -> None:
        async with self._redis.pipeline(transaction=True) as pipeline:
            for key, value in values.items():
                pipeline.set(key, value, ex=ttl_seconds)
            await pipeline.execute()

    async def set_if_version_matches(
        self,
        key: str,
        value: str,
        *,
        version_key: str,
        version: bytes | str | None,
        ttl_seconds: int,
    ) -> bool:
        return bool(await self._redis.eval("""
            if (redis.call('GET', KEYS[2]) or '') ~= ARGV[2] then return 0 end
            if tonumber(ARGV[3]) <= 0 then
                redis.call('DEL', KEYS[1])
                return 0
            end
            redis.call('SET', KEYS[1], ARGV[1], 'EX', ARGV[3])
            return 1
        """, 2, key, version_key, value, version or "", ttl_seconds))

    async def consume_if_equal(self, key: str, expected: str) -> bool:
        return bool(await self._redis.eval("""
            if redis.call('GET', KEYS[1]) ~= ARGV[1] then return 0 end
            return redis.call('DEL', KEYS[1])
        """, 1, key, expected))

    async def verify_otp(self, *, code_key: str, attempts_key: str, code: str, max_attempts: int, invalidate_at_limit: bool = False) -> int:
        return int(await self._redis.eval("""
            local attempts = tonumber(redis.call('GET', KEYS[2]) or '0')
            if attempts >= tonumber(ARGV[2]) then return -2 end
            local stored = redis.call('GET', KEYS[1])
            if not stored then return 0 end
            if stored ~= ARGV[1] then
                local count = redis.call('INCR', KEYS[2])
                local ttl = redis.call('PTTL', KEYS[1])
                redis.call('PEXPIRE', KEYS[2], math.max(ttl, 1))
                if count >= tonumber(ARGV[2]) then
                    redis.call('DEL', KEYS[1])
                    if ARGV[3] == '1' then return -1 end
                    return -2
                end
                return -1
            end
            redis.call('DEL', KEYS[1], KEYS[2])
            return 1
        """, 2, code_key, attempts_key, code, max_attempts, "1" if invalidate_at_limit else "0"))

    async def delete(self, key: str) -> None:
        await self._redis.delete(key)

    async def delete_by_pattern(self, pattern: str) -> None:
        keys = [key async for key in self._redis.scan_iter(match=pattern, count=500)]
        if keys:
            await self._redis.delete(*keys)

    async def delete_product_details(self, *, ids: set[int], slugs: set[str]) -> None:
        targets = {str(product_id) for product_id in ids}
        keys = []
        async for key in self._redis.scan_iter(match="products:*", count=500):
            name = key.decode() if isinstance(key, bytes) else key
            parts = name.split(":", 3)
            if len(parts) == 4 and (
                (parts[1] == "detail" and parts[2] in targets)
                or (parts[1] == "slug" and parts[2] in slugs)
            ):
                keys.append(key)
        if keys:
            await self._redis.delete(*keys)

    async def exists(self, key: str) -> bool:
        return bool(await self._redis.exists(key))

    async def incr(self, key: str) -> int:
        return int(await self._redis.incr(key))

    async def expire(self, key: str, ttl_seconds: int) -> None:
        await self._redis.expire(key, ttl_seconds)


class RedisLockService:
    async def acquire(self, *, redis_service: RedisService, key: str, ttl_seconds: int) -> bool:
        return await redis_service.set_if_not_exists(key, "1", ttl_seconds=ttl_seconds)

    async def release(self, *, redis_service: RedisService, key: str) -> None:
        await redis_service.delete(key)
