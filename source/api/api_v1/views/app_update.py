from datetime import UTC, datetime
from typing import Annotated

from dishka.integrations.fastapi import FromDishka, inject
from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from sqlalchemy.ext.asyncio import AsyncSession

from source.api.dependencies import get_current_user_optional, require_permission
from source.common.commiter import Commiter
from source.db.models.app_update import AppRelease
from source.db.models.user import User
from source.schemas.pydantic.app_update import AppCheck, Policy, Releases, Report, Store, UpdateRequest
from source.services.app_update import overview, record_installation, save_release
from source.services.redis import RedisService

router = APIRouter(tags=["app-updates"])


@router.get("/mobile/updates/{store}")
@inject
async def check_update(
    store: Store, build: Annotated[int, Query(ge=1, le=2_100_000_000)], response: Response,
    session: FromDishka[AsyncSession] = None,
) -> AppCheck:
    response.headers["Cache-Control"] = "no-store"
    release = await session.get(AppRelease, store)
    policy = Policy.model_validate(release.policy) if release else Policy()
    return AppCheck(store=store, decision=policy.decision(build, datetime.now(UTC)),
                    policy=policy if policy.enabled else None)


@router.post("/mobile/updates/{store}/report", status_code=204)
@inject
async def report_update(
    store: Store, body: Report, request: Request,
    user: User | None = Depends(get_current_user_optional),
    session: FromDishka[AsyncSession] = None,
    redis: FromDishka[RedisService] = None,
    commiter: FromDishka[Commiter] = None,
):
    # Statistics are independent of the public check, including during Redis downtime.
    key = f"app-report:{request.client.host if request.client else 'unknown'}:{int(datetime.now(UTC).timestamp()) // 60}"
    count = await redis.incr(key)
    if count == 1:
        await redis.expire(key, 120)
    if count > 180:
        raise HTTPException(429, "Слишком много запросов")
    await record_installation(session, store, body, user.id if user else None)
    await commiter.commit()
    return Response(status_code=204)


@router.get("/admin/settings/updates")
@inject
async def list_releases(
    user: User = Depends(require_permission("admin:settings:read")),
    session: FromDishka[AsyncSession] = None,
) -> Releases:
    return await overview(session)


@router.patch("/admin/settings/updates/{store}")
@inject
async def update_release(
    store: Store, body: UpdateRequest,
    user: User = Depends(require_permission("admin:settings:update")),
    session: FromDishka[AsyncSession] = None,
    commiter: FromDishka[Commiter] = None,
) -> Releases:
    try:
        saved = await save_release(session, store, body, user)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    if not saved:
        raise HTTPException(409, "Правила уже изменились. Обновите данные и повторите попытку.")
    result = await overview(session)
    await commiter.commit()
    return result
