from typing import Any
from secrets import compare_digest
from json import JSONDecodeError

from dishka.integrations.fastapi import FromDishka, inject
from fastapi import Depends, Header, HTTPException, Query, Request, status
from starlette.datastructures import UploadFile
from jose import JWTError, jwt
from pydantic import TypeAdapter, ValidationError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from source.schemas.pydantic.constraints import DatabaseId
from source.config.settings import settings
from source.db.models.user import User
from source.db.models.choises.enum import UserRole
from source.services.admin_auth import PermissionService, STAFF_ROLES
from source.utils.validation import validate_no_null_characters
from source.services.redis import RedisService
from source.db.models.pickup_point import PickupPoint

_DATABASE_ID_ADAPTER = TypeAdapter(DatabaseId)


def _reject_null_text(value: Any) -> None:
    try:
        validate_no_null_characters(value)
    except ValueError as error:
        raise HTTPException(status_code=400, detail=str(error)) from error


async def validate_text_input(request: Request):
    _reject_null_text((request.query_params.multi_items(), request.path_params))
    if getattr(request.scope.get("route"), "body_field", None) is None:
        yield
        return
    form = None
    try:
        media_type = request.headers.get("content-type", "").split(";", 1)[0].strip().lower()
        if media_type == "application/json" or media_type.endswith("+json"):
            try:
                body = await request.json() if await request.body() else None
            except (JSONDecodeError, UnicodeDecodeError) as error:
                raise HTTPException(status_code=400, detail="Некорректный JSON") from error
            _reject_null_text(body)
        elif media_type in {"application/x-www-form-urlencoded", "multipart/form-data"}:
            form = await request.form()
            _reject_null_text([
                (key, (value.filename, value.content_type) if isinstance(value, UploadFile) else value)
                for key, value in form.multi_items()
            ])
        yield
    finally:
        if form is not None:
            await form.close()


@inject
async def select_store_context(
    store_id: DatabaseId | None = Query(default=None, ge=1, le=2**63 - 1),
    x_store_id: DatabaseId | None = Header(default=None, ge=1, le=2**63 - 1),
    session: FromDishka[AsyncSession] = None,
) -> None:
    selected_id = store_id if store_id is not None else x_store_id
    if selected_id is None:
        selected_id = await session.scalar(select(PickupPoint.id).where(
            PickupPoint.is_active.is_(True), PickupPoint.is_deleted.is_(False),
        ).order_by(PickupPoint.sort_order, PickupPoint.id).limit(1))
    await _set_store(session, selected_id)


@inject
async def select_explicit_store(
    store_id: DatabaseId | None = Query(default=None),
    x_store_id: DatabaseId | None = Header(default=None),
    session: FromDishka[AsyncSession] = None,
) -> None:
    # Ads must stay global until the customer has a selected store.
    await _set_store(session, store_id if store_id is not None else x_store_id)


async def _set_store(session: AsyncSession, selected_id: int | None) -> None:
    if selected_id is not None:
        store = await session.scalar(select(PickupPoint.id).where(
            PickupPoint.id == selected_id,
            PickupPoint.is_active.is_(True),
            PickupPoint.is_deleted.is_(False),
        ))
        if store is None:
            raise HTTPException(status_code=404, detail="Магазин недоступен")
    session.info["store_id"] = selected_id


@inject
async def get_current_user(
    authorization: str | None = Header(default=None),
    session: FromDishka[AsyncSession] = None,
    redis_service: FromDishka[RedisService] = None,
) -> User:
    payload = await resolve_access_token(
        authorization=authorization,
        redis_service=redis_service,
    )
    return await resolve_current_user_by_payload(
        token_payload=payload,
        session=session,
    )


@inject
async def get_current_user_optional(
    authorization: str | None = Header(default=None),
    session: FromDishka[AsyncSession] = None,
    redis_service: FromDishka[RedisService] = None,
) -> User | None:
    if not authorization:
        return None
    try:
        payload = await resolve_access_token(
            authorization=authorization,
            redis_service=redis_service,
        )
        return await resolve_current_user_by_payload(
            token_payload=payload,
            session=session,
        )
    except HTTPException:
        return None


async def require_admin_or_manager(current_user: User = Depends(get_current_user)) -> User:
    if current_user.role not in {UserRole.ADMIN, UserRole.MANAGER}:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Недостаточно прав")
    return current_user


def require_permission(permission: str):
    @inject
    async def dependency(
        current_user: User = Depends(get_current_user),
        permission_service: FromDishka[PermissionService] = None,
    ) -> User:
        if current_user.role not in STAFF_ROLES:
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Недостаточно прав")
        if permission not in permission_service.get_user_permissions(role=current_user.role):
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Недостаточно прав")
        return current_user

    return dependency


@inject
async def verify_access_token(
    authorization: str | None = Header(default=None),
    redis_service: FromDishka[RedisService] = None,
) -> dict[str, Any]:
    return await resolve_access_token(
        authorization=authorization,
        redis_service=redis_service,
    )


async def resolve_access_token(
    *,
    authorization: str | None,
    redis_service: RedisService | None = None,
) -> dict[str, Any]:
    if not authorization:
        raise_unauthorized()

    scheme, _, token = authorization.partition(" ")
    if scheme.lower() != "bearer" or not token:
        raise_unauthorized()

    try:
        payload = jwt.decode(
            token=token,
            key=settings.auth.jwt_secret_key,
            algorithms=[settings.auth.jwt_algorithm],
        )
    except JWTError:
        raise_unauthorized()

    if payload.get("token_type") != "access":
        raise_unauthorized()
    user_id = payload.get("user_id")
    if isinstance(user_id, str):
        try:
            user_id = int(user_id)
        except ValueError:
            raise_unauthorized()
    try:
        payload["user_id"] = _DATABASE_ID_ADAPTER.validate_python(user_id, strict=True)
    except ValidationError:
        raise_unauthorized()
    if payload.get("role") is None:
        raise_unauthorized()

    await check_access_token_blacklist(payload=payload, redis_service=redis_service)

    return payload


async def check_access_token_blacklist(
    *,
    payload: dict[str, Any],
    redis_service: RedisService | None = None,
) -> None:
    jti = payload.get("jti")
    if not jti:
        raise_unauthorized()
    if redis_service is None:
        return
    key = f"auth:blacklist:access:{jti}"
    if payload.get("role") == UserRole.CUSTOMER:
        revoked, cutoff = await redis_service.mget(key, f"auth:revoked_before:{payload['user_id']}")
        if revoked is not None:
            raise_unauthorized()
        if cutoff is not None:
            issued = payload.get("iat_us")
            if issued is None:
                issued = int(payload.get("iat", 0)) * 1_000_000
            if issued <= int(cutoff):
                raise_unauthorized()
    elif await redis_service.exists(key):
        raise_unauthorized()


async def resolve_current_user(
    *,
    authorization: str | None,
    session: AsyncSession,
    redis_service: RedisService | None = None,
) -> User:
    payload = await resolve_access_token(
        authorization=authorization,
        redis_service=redis_service,
    )
    return await resolve_current_user_by_payload(
        token_payload=payload,
        session=session,
    )


async def resolve_current_user_by_payload(
    *,
    token_payload: dict[str, Any],
    session: AsyncSession,
) -> User:
    user_id = token_payload.get("user_id")
    if user_id is None:
        raise_unauthorized()

    result = await session.execute(select(User).where(User.id == int(user_id)))
    user = result.scalar_one_or_none()
    if user is None:
        raise_unauthorized()
    if not user.is_active or user.is_deleted or user.is_blocked:
        raise_unauthorized()
    return user


def raise_unauthorized() -> None:
    raise HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Пользователь не авторизован",
        headers={"WWW-Authenticate": "Bearer"},
    )


async def verify_one_c_token(authorization: str | None = Header(default=None)) -> None:
    if not authorization:
        raise_integration_unauthorized()

    scheme, _, token = authorization.partition(" ")
    if scheme.lower() != "bearer" or not token:
        raise_integration_unauthorized()
    if not settings.one_c.api_token or not compare_digest(token.encode("utf-8"), settings.one_c.api_token.encode("utf-8")):
        raise_integration_unauthorized()


def raise_integration_unauthorized() -> None:
    raise HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Неверный integration token",
        headers={"WWW-Authenticate": "Bearer"},
    )
