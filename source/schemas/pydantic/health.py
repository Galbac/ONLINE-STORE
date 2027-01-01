from typing import Literal

from pydantic import BaseModel


class HealthResponse(BaseModel):
    status: str
    service: str
    version: str | None = None
    environment: str | None = None


class HealthDbResponse(BaseModel):
    status: str
    database: str
    latency_ms: int | None = None
    message: str | None = None


class HealthRedisResponse(BaseModel):
    status: str
    service: str
    latency_ms: float


class HealthStorageResponse(BaseModel):
    status: str
    storage_type: str
    readable: bool | None = None
    writable: bool | None = None
    available: bool | None = None
    latency_ms: int | None = None
    message: str | None = None


class HealthOneCResponse(BaseModel):
    status: str
    enabled: bool
    available: bool
    latency_ms: int | None = None
    message: str | None = None


class HealthCheck(BaseModel):
    status: Literal["ok", "error", "disabled"]
    latency_ms: int | None = None


class AdminSystemHealth(BaseModel):
    database: HealthCheck
    redis: HealthCheck
    storage: HealthCheck
    one_c: HealthCheck
