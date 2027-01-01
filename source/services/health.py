import asyncio
from time import perf_counter

from source.config.settings import Settings
from source.schemas.pydantic.health import (
    AdminSystemHealth, HealthCheck, HealthDbResponse, HealthOneCResponse,
    HealthRedisResponse, HealthResponse, HealthStorageResponse,
)
from source.utils.health import DatabaseHealthChecker


class HealthService:
    def get_health(self, *, config: Settings) -> HealthResponse:
        return HealthResponse(
            status="ok",
            service=config.app.name,
            version=config.app.version or None,
            environment=config.app.environment if config.app.health_show_environment else None,
        )

    async def check_db(
        self,
        *,
        session,
        config: Settings,
        database_health_checker: DatabaseHealthChecker,
    ) -> HealthDbResponse:
        started_at = perf_counter()
        await asyncio.wait_for(
            database_health_checker.check(session=session),
            timeout=config.app.health_db_timeout_seconds,
        )
        latency_ms = int((perf_counter() - started_at) * 1000)
        return HealthDbResponse(
            status="ok",
            database="postgresql",
            latency_ms=latency_ms,
        )

    async def check_storage(
        self,
        *,
        config: Settings,
        storage_service,
    ) -> HealthStorageResponse:
        started_at = perf_counter()
        result = await asyncio.wait_for(
            storage_service.health_check(check_write=config.app.health_storage_check_write),
            timeout=config.app.health_storage_timeout_seconds,
        )
        latency_ms = int((perf_counter() - started_at) * 1000)
        if config.media.storage == "local":
            return HealthStorageResponse(
                status="ok",
                storage_type="local",
                readable=result.get("readable") is True,
                writable=result.get("writable") if result.get("writable") is not None else None,
            )
        return HealthStorageResponse(
            status="ok",
            storage_type=config.media.storage,
            available=result.get("available") is True,
            latency_ms=latency_ms,
        )

    async def check_1c(
        self,
        *,
        config: Settings,
        one_c_integration_service,
    ) -> HealthOneCResponse:
        if not config.one_c.sync_enabled:
            return HealthOneCResponse(
                status="disabled",
                enabled=False,
                available=False,
            )
        if not config.one_c.api_url:
            return HealthOneCResponse(
                status="error",
                enabled=True,
                available=False,
                message="Сервис 1С недоступен",
            )

        started_at = perf_counter()
        await asyncio.wait_for(
            one_c_integration_service.health_check(timeout_seconds=config.one_c.health_timeout_seconds),
            timeout=config.one_c.health_timeout_seconds,
        )
        latency_ms = int((perf_counter() - started_at) * 1000)
        return HealthOneCResponse(
            status="ok",
            enabled=True,
            available=True,
            latency_ms=latency_ms,
        )

    async def check_redis(self, *, redis_service) -> HealthRedisResponse:
        started = perf_counter()
        await redis_service.set("healthcheck_ping", "ok", ttl_seconds=5)
        val = await redis_service.get("healthcheck_ping")
        return HealthRedisResponse(
            status="ok" if val in ("ok", b"ok") else "error",
            service="redis",
            latency_ms=round((perf_counter() - started) * 1000, 2),
        )

    async def cached_one_c(
        self, *, config: Settings, redis_service, health_cache_service, one_c_integration_service,
    ) -> HealthOneCResponse:
        use_cache = (
            config.one_c.sync_enabled
            and bool(config.one_c.api_url)
            and config.app.health_1c_cache_ttl_seconds > 0
        )
        response = await health_cache_service.get_1c_status(redis_service=redis_service) if use_cache else None
        if response is None or not response.enabled:
            try:
                response = await self.check_1c(
                    config=config,
                    one_c_integration_service=one_c_integration_service,
                )
            except Exception:
                response = HealthOneCResponse(
                    status="error",
                    enabled=True,
                    available=False,
                    message="Сервис 1С недоступен",
                )
            if use_cache:
                await health_cache_service.set_1c_status(
                    redis_service=redis_service,
                    response=response,
                    ttl_seconds=config.app.health_1c_cache_ttl_seconds,
                )
        return response

    async def summary(
        self, *, session, config: Settings, redis_service, database_health_checker, storage_service,
        health_cache_service, one_c_integration_service,
    ) -> AdminSystemHealth:
        async def measure(probe) -> HealthCheck:
            started = perf_counter()
            try:
                async with asyncio.timeout(8):
                    result = await probe
            except Exception:
                return HealthCheck(status="error")
            if isinstance(result, HealthOneCResponse) and not result.enabled:
                return HealthCheck(status="disabled")
            failed = result.status != "ok" or any(
                getattr(result, flag, None) is False for flag in ("available", "readable", "writable")
            )
            latency = getattr(result, "latency_ms", None)
            return HealthCheck(
                status="error" if failed else "ok",
                latency_ms=round(latency if latency is not None else (perf_counter() - started) * 1000),
            )

        database, redis, storage, one_c = await asyncio.gather(
            measure(self.check_db(session=session, config=config, database_health_checker=database_health_checker)),
            measure(self.check_redis(redis_service=redis_service)),
            measure(self.check_storage(config=config, storage_service=storage_service)),
            measure(self.cached_one_c(
                config=config, redis_service=redis_service, health_cache_service=health_cache_service,
                one_c_integration_service=one_c_integration_service,
            )),
        )
        return AdminSystemHealth(database=database, redis=redis, storage=storage, one_c=one_c)
