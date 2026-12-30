from typing import Annotated

from dishka.integrations.fastapi import FromDishka, inject
from fastapi import APIRouter, Depends, HTTPException, Query, Response, status
from sqlalchemy.ext.asyncio import AsyncSession

from source.schemas.pydantic.constraints import DatabaseId, PaginationLimit, PaginationPage
from source.api.dependencies import get_current_user_optional, require_permission, select_explicit_store
from source.common.commiter import Commiter
from source.db.models.user import User
from source.repositories.banner import BannerRepository
from source.schemas.pydantic.banner import (
    AdminBannerListResponse,
    AdminBannerResponse,
    BannerChannel,
    BannerClickRequest,
    BannerCreateRequest,
    BannerListResponse,
    BannerUpdateRequest,
)
from source.services.admin_auth import PermissionService
from source.services.banner import BannerChangedError, BannerPublicationError, BannerService

router = APIRouter(tags=["banners"])


@router.get("/banners", response_model=BannerListResponse, dependencies=[Depends(select_explicit_store)])
@inject
async def get_active_banners(
    channel: BannerChannel = "web",
    session: FromDishka[AsyncSession] = None,
    banner_repository: FromDishka[BannerRepository] = None,
    banner_service: FromDishka[BannerService] = None,
) -> BannerListResponse:
    return await banner_service.get_active_banners(
        channel=channel,
        session=session,
        banner_repository=banner_repository,
    )


@router.post(
    "/banners/{banner_id}/clicks", status_code=status.HTTP_204_NO_CONTENT, dependencies=[Depends(select_explicit_store)],
)
@inject
async def track_banner_click(
    banner_id: DatabaseId,
    body: BannerClickRequest,
    current_user: User | None = Depends(get_current_user_optional),
    session: FromDishka[AsyncSession] = None,
    banner_repository: FromDishka[BannerRepository] = None,
    commiter: FromDishka[Commiter] = None,
) -> Response:
    visitor_key = f"u:{current_user.id}" if current_user else f"g:{body.visitor_id.hex}"
    if not await banner_repository.track_click(
        session=session, banner_id=banner_id, visitor_key=visitor_key, placement=body.placement,
    ):
        raise HTTPException(status_code=404, detail="Баннер недоступен")
    await commiter.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)



def check_push_permission(body, user: User, permissions: PermissionService) -> None:
    if "push_title" in body.model_fields_set and "admin:notifications:update" not in permissions.get_user_permissions(role=user.role):
        raise HTTPException(status_code=403, detail="Нет права на рассылку уведомлений")


@router.get("/admin/banners", response_model=AdminBannerListResponse, status_code=status.HTTP_200_OK)
@inject
async def get_admin_banners(
    current_user: User = Depends(require_permission("admin:settings:read")),
    session: FromDishka[AsyncSession] = None,
    banner_repository: FromDishka[BannerRepository] = None,
    banner_service: FromDishka[BannerService] = None,
    page: PaginationPage = 1,
    limit: PaginationLimit = 20,
    q: Annotated[str | None, Query(max_length=255, pattern=r"^[^\x00]*$")] = None,
    is_active: bool | None = None,
    has_image: bool | None = None,
    banner_id: DatabaseId | None = None,
) -> AdminBannerListResponse:
    return await banner_service.get_all_banners(
        session=session,
        banner_repository=banner_repository,
        page=page, limit=limit,
        q=q, is_active=is_active, has_image=has_image, banner_id=banner_id,
    )


@router.post("/admin/banners", response_model=AdminBannerResponse, status_code=status.HTTP_201_CREATED)
@inject
async def create_admin_banner(
    body: BannerCreateRequest,
    permissions: FromDishka[PermissionService] = None,
    current_user: User = Depends(require_permission("admin:settings:update")),
    session: FromDishka[AsyncSession] = None,
    banner_repository: FromDishka[BannerRepository] = None,
    banner_service: FromDishka[BannerService] = None,
    commiter: FromDishka[Commiter] = None,
) -> AdminBannerResponse:
    check_push_permission(body, current_user, permissions)
    try:
        return await banner_service.create_banner(
            session=session,
            banner_repository=banner_repository,
            commiter=commiter,
            data=body,
        )
    except BannerPublicationError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.patch(
    "/admin/banners/{banner_id}",
    response_model=AdminBannerResponse,
    status_code=status.HTTP_200_OK,
    responses={404: {"description": "Баннер не найден"}},
)
@inject
async def update_admin_banner(
    banner_id: DatabaseId,
    body: BannerUpdateRequest,
    permissions: FromDishka[PermissionService] = None,
    current_user: User = Depends(require_permission("admin:settings:update")),
    session: FromDishka[AsyncSession] = None,
    banner_repository: FromDishka[BannerRepository] = None,
    banner_service: FromDishka[BannerService] = None,
    commiter: FromDishka[Commiter] = None,
) -> AdminBannerResponse:
    check_push_permission(body, current_user, permissions)
    try:
        banner = await banner_service.update_banner(
            session=session,
            banner_repository=banner_repository,
            commiter=commiter,
            banner_id=banner_id,
            data=body,
        )
    except BannerChangedError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Баннер уже изменился. Загрузите новую версию перед сохранением.",
        ) from exc
    except BannerPublicationError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if banner is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Баннер не найден")
    return banner


@router.delete(
    "/admin/banners/{banner_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    responses={404: {"description": "Баннер не найден"}},
)
@inject
async def delete_admin_banner(
    banner_id: DatabaseId,
    current_user: User = Depends(require_permission("admin:settings:update")),
    session: FromDishka[AsyncSession] = None,
    banner_repository: FromDishka[BannerRepository] = None,
    banner_service: FromDishka[BannerService] = None,
    commiter: FromDishka[Commiter] = None,
) -> None:
    deleted = await banner_service.delete_banner(
        session=session,
        banner_repository=banner_repository,
        commiter=commiter,
        banner_id=banner_id,
    )
    if not deleted:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Баннер не найден")
