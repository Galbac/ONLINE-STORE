from dishka.integrations.fastapi import FromDishka, inject
from fastapi import APIRouter, Depends, HTTPException, Query, Request
from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncSession

from source.api.dependencies import get_current_user, require_permission
from source.common.commiter import Commiter
from source.db.models.user import User
from source.repositories.admin_audit_log import AdminAuditLogRepository
from source.repositories.delivery_settings import DeliverySettingsRepository
from source.schemas.pydantic.address_search import (
    CheckResult, SearchChange, SearchCheck, SearchOverview, SearchPreferences, SearchQuery, SearchResult,
)
from source.services import address_search
from source.services.admin_auth import AuditLogService

router = APIRouter(tags=["address-search"])


async def limit_search(redis: Redis, identity: str | int) -> None:
    key = f"address-limit:{identity}"
    async with redis.pipeline() as pipe:
        pipe.incr(key)
        pipe.expire(key, 60, nx=True)
        requests, _ = await pipe.execute()
    if requests > 60:
        raise HTTPException(429, "Слишком много запросов. Повторите через минуту")


async def preferences(session: AsyncSession, repository: DeliverySettingsRepository) -> SearchPreferences:
    row = await repository.get(session=session)
    return SearchPreferences.model_validate(row.address_search if row and row.address_search else {})


@router.post("/delivery/addresses/suggest", responses={429: {"description": "Слишком много запросов"}})
@inject
async def suggest_delivery_address(
    request: Request,
    payload: SearchQuery,
    session: FromDishka[AsyncSession],
    redis: FromDishka[Redis],
    repository: FromDishka[DeliverySettingsRepository],
) -> SearchResult:
    await limit_search(redis, f"ip:{request.client.host if request.client else 'unknown'}")
    return await address_search.search(payload, "website", await preferences(session, repository), redis)


@router.post("/profile/addresses/suggest")
@inject
async def suggest_address(
    payload: SearchQuery,
    session: FromDishka[AsyncSession],
    redis: FromDishka[Redis],
    repository: FromDishka[DeliverySettingsRepository],
    user: User = Depends(get_current_user),
) -> SearchResult:
    await limit_search(redis, user.id)
    return await address_search.search(payload, "website", await preferences(session, repository), redis)


@router.post("/admin/delivery/address-search/suggest")
@inject
async def suggest_admin_address(
    payload: SearchQuery,
    session: FromDishka[AsyncSession],
    redis: FromDishka[Redis],
    repository: FromDishka[DeliverySettingsRepository],
    user: User = Depends(require_permission("admin:delivery:read")),
) -> SearchResult:
    await limit_search(redis, user.id)
    return await address_search.search(payload, "admin", await preferences(session, repository), redis)


@router.get("/admin/delivery/address-search")
@inject
async def get_search_settings(
    session: FromDishka[AsyncSession],
    redis: FromDishka[Redis],
    repository: FromDishka[DeliverySettingsRepository],
    days: int = Query(default=1, ge=1, le=30),
    refresh_quota: bool = False,
    user: User = Depends(require_permission("admin:delivery:read")),
) -> SearchOverview:
    if refresh_quota:
        await address_search.refresh_dadata_quota(redis)
    return await address_search.overview(await preferences(session, repository), days, redis, history_days=30)


@router.get("/admin/delivery/address-search/history")
@inject
async def search_history(
    session: FromDishka[AsyncSession],
    logs: FromDishka[AdminAuditLogRepository],
    before: int | None = Query(default=None, gt=0),
    limit: int = Query(default=4, ge=1, le=51),
    user: User = Depends(require_permission("admin:delivery:update")),
) -> list[SearchChange]:
    entries = await logs.address_search_changes(session=session, before=before, limit=limit + 1)
    result = []
    for index, entry in enumerate(entries[:limit]):
        previous = entry.details.get("previous")
        if previous is None and index + 1 < len(entries):
            previous = entries[index + 1].details
        result.append(SearchChange(
            id=entry.id, created_at=entry.created_date, login=entry.login,
            previous=previous, current=entry.details,
        ))
    return result


@router.patch("/admin/delivery/address-search")
@inject
async def save_search_settings(
    request: Request,
    payload: SearchPreferences,
    session: FromDishka[AsyncSession],
    repository: FromDishka[DeliverySettingsRepository],
    audit: FromDishka[AuditLogService],
    logs: FromDishka[AdminAuditLogRepository],
    commiter: FromDishka[Commiter],
    user: User = Depends(require_permission("admin:delivery:update")),
) -> SearchPreferences:
    row, _ = await repository.get_or_create_default(session=session)
    previous = SearchPreferences.model_validate(row.address_search or {})
    if previous == payload:
        return payload
    await repository.update(session=session, delivery_settings=row, data={"address_search": payload.model_dump()})
    await audit.log_action(
        session=session, audit_log_repository=logs, user_id=user.id,
        login=user.email or user.phone or str(user.id), event="update_address_search", status="success",
        ip_address=request.client.host if request.client else None, user_agent=request.headers.get("user-agent"),
        details={**payload.model_dump(), "previous": previous.model_dump()},
    )
    await commiter.commit()
    return payload


@router.post("/admin/delivery/address-search/check")
@inject
async def check_address_search(
    payload: SearchCheck,
    redis: FromDishka[Redis],
    user: User = Depends(require_permission("admin:delivery:update")),
) -> list[CheckResult]:
    await limit_search(redis, user.id)
    return await address_search.check(payload, redis)
