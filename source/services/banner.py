from pydantic import ValidationError
from sqlalchemy.ext.asyncio import AsyncSession

from source.common.commiter import Commiter
from source.repositories.banner import BannerRepository
from source.schemas.pydantic.banner import (
    BannerChannel,
    BannerCreateRequest,
    BannerListResponse,
    BannerPublication,
    BannerResponse,
    BannerUpdateRequest,
)


class BannerPublicationError(Exception):
    pass


class BannerService:
    async def get_active_banners(
        self,
        *,
        session: AsyncSession,
        banner_repository: BannerRepository,
        channel: BannerChannel = "web",
    ) -> BannerListResponse:
        banners = await banner_repository.get_active_banners(session=session, channel=channel)
        return BannerListResponse(
            items=[BannerResponse.model_validate(b) for b in banners],
            total=len(banners), page=1, limit=len(banners), pages=int(bool(banners)),
        )

    async def get_all_banners(
        self,
        *,
        session: AsyncSession,
        banner_repository: BannerRepository,
        page: int = 1,
        limit: int = 20,
        q: str | None = None,
        is_active: bool | None = None,
        has_image: bool | None = None,
    ) -> BannerListResponse:
        banners, total = await banner_repository.get_all(
            session=session, page=page, limit=limit,
            q=q, is_active=is_active, has_image=has_image,
        )
        return BannerListResponse(
            items=[BannerResponse.model_validate(b) for b in banners],
            total=total, page=page, limit=limit, pages=(total + limit - 1) // limit,
        )

    async def create_banner(
        self,
        *,
        session: AsyncSession,
        banner_repository: BannerRepository,
        commiter: Commiter,
        data: BannerCreateRequest,
    ) -> BannerResponse:
        banner = await banner_repository.create(
            session=session,
            **data.model_dump(),
        )
        await commiter.commit()
        return BannerResponse.model_validate(banner)

    async def update_banner(
        self,
        *,
        session: AsyncSession,
        banner_repository: BannerRepository,
        commiter: Commiter,
        banner_id: int,
        data: BannerUpdateRequest,
    ) -> BannerResponse | None:
        banner = await banner_repository.get_by_id(session=session, banner_id=banner_id)
        if banner is None:
            return None
        changes = data.model_dump(exclude_unset=True)
        try:
            BannerPublication.model_validate({
                key: changes.get(key, getattr(banner, key)) for key in BannerPublication.model_fields
            })
        except ValidationError as exc:
            raise BannerPublicationError("Проверьте даты и места показа баннера") from exc
        updated = await banner_repository.update(
            session=session,
            banner=banner,
            **changes,
        )
        await commiter.commit()
        return BannerResponse.model_validate(updated)

    async def delete_banner(
        self,
        *,
        session: AsyncSession,
        banner_repository: BannerRepository,
        commiter: Commiter,
        banner_id: int,
    ) -> bool:
        banner = await banner_repository.get_by_id(session=session, banner_id=banner_id)
        if banner is None:
            return False
        await banner_repository.delete(session=session, banner=banner)
        await commiter.commit()
        return True
