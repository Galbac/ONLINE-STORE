from sqlalchemy import desc, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from source.db.models.banner import Banner
from source.schemas.pydantic.banner import BannerChannel


class BannerRepository:
    async def get_active_banners(self, *, session: AsyncSession, channel: BannerChannel = "web") -> list[Banner]:
        placement = or_(Banner.hero_enabled, Banner.stories_enabled, Banner.feed_enabled) if channel == "app" else Banner.web_enabled
        stmt = (
            select(Banner)
            .where(
                Banner.is_active.is_(True),
                placement,
                or_(Banner.starts_at.is_(None), Banner.starts_at <= func.now()),
                or_(Banner.ends_at.is_(None), Banner.ends_at > func.now()),
            )
            .order_by(Banner.sort_order.asc(), desc(Banner.id))
        )
        result = await session.execute(stmt)
        return list(result.scalars().all())

    async def get_all(
        self, *, session: AsyncSession, page: int, limit: int, q: str | None = None,
        is_active: bool | None = None, has_image: bool | None = None,
    ) -> tuple[list[Banner], int]:
        filters = []
        if is_active is not None:
            filters.append(Banner.is_active.is_(is_active))
        if has_image is not None:
            image = func.coalesce(func.trim(Banner.image_url), "")
            mobile = func.coalesce(func.trim(Banner.mobile_image_url), "")
            present = or_(image != "", mobile != "")
            filters.append(present if has_image else ~present)
        if q and q.strip():
            filters.append(or_(*(
                field.icontains(q.strip(), autoescape=True)
                for field in (Banner.title, Banner.subtitle, Banner.badge, Banner.link)
            )))
        total = await session.scalar(select(func.count(Banner.id)).where(*filters)) or 0
        stmt = select(Banner).where(*filters).order_by(Banner.sort_order.asc(), desc(Banner.id))
        result = await session.execute(stmt.offset((page - 1) * limit).limit(limit))
        return list(result.scalars().all()), total

    async def get_by_id(self, *, session: AsyncSession, banner_id: int) -> Banner | None:
        stmt = select(Banner).where(Banner.id == banner_id).with_for_update()
        result = await session.execute(stmt)
        return result.scalar_one_or_none()

    async def create(self, *, session: AsyncSession, **kwargs) -> Banner:
        banner = Banner(**kwargs)
        session.add(banner)
        await session.flush()
        await session.refresh(banner)
        return banner

    async def update(self, *, session: AsyncSession, banner: Banner, **kwargs) -> Banner:
        for key, value in kwargs.items():
            setattr(banner, key, value)
        session.add(banner)
        await session.flush()
        await session.refresh(banner)
        return banner

    async def delete(self, *, session: AsyncSession, banner: Banner) -> None:
        await session.delete(banner)
        await session.flush()
