from sqlalchemy import desc, func, literal, or_, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from source.db.models.banner import Banner, BannerClick
from source.db.models.pickup_point import PickupPoint
from source.schemas.pydantic.banner import BannerChannel


_placements = {
    "web": Banner.web_enabled,
    "hero": Banner.hero_enabled,
    "story": Banner.stories_enabled,
    "feed": Banner.feed_enabled,
    "push": Banner.push_sent,
}


def _visible_in_store(session: AsyncSession):
    return or_(Banner.store_id.is_(None), Banner.store_id == session.info.get("store_id"))


class BannerRepository:
    async def store_available(self, session: AsyncSession, store_id: int) -> bool:
        return await session.scalar(select(PickupPoint.id).where(
            PickupPoint.id == store_id, PickupPoint.is_active, ~PickupPoint.is_deleted,
        ).with_for_update(read=True)) is not None

    async def track_click(self, *, session: AsyncSession, banner_id: int, visitor_key: str, placement: str) -> bool:
        source = select(Banner.id, literal(placement), literal(visitor_key), literal(1)).where(
            _visible_in_store(session),
            Banner.id == banner_id, Banner.is_active.is_(True), _placements[placement].is_(True),
            or_(Banner.starts_at.is_(None), Banner.starts_at <= func.now()),
            or_(Banner.ends_at.is_(None), Banner.ends_at > func.now()),
        )
        stmt = insert(BannerClick).from_select(
            ["banner_id", "placement", "visitor_key", "click_count"], source,
        ).on_conflict_do_update(
            index_elements=[BannerClick.banner_id, BannerClick.placement, BannerClick.visitor_key],
            set_={"click_count": BannerClick.click_count + 1},
        ).returning(BannerClick.banner_id)
        return await session.scalar(stmt) is not None

    async def click_stats(self, session: AsyncSession, ids: list[int]) -> dict[int, dict[str, int]]:
        columns = [
            func.sum(BannerClick.click_count).label("total"),
            func.count(BannerClick.visitor_key.distinct()).label("unique"),
        ]
        for name in _placements:
            condition = BannerClick.placement == name
            columns.extend([
                func.coalesce(func.sum(BannerClick.click_count).filter(condition), 0).label(name),
                func.count().filter(condition).label(f"{name}_unique"),
            ])
        rows = await session.execute(select(BannerClick.banner_id, *columns).where(
            BannerClick.banner_id.in_(ids),
        ).group_by(BannerClick.banner_id))
        return {row[0]: {column.name: int(value) for column, value in zip(columns, row[1:])} for row in rows}

    async def get_active_banners(self, *, session: AsyncSession, channel: BannerChannel = "web") -> list[Banner]:
        placement = or_(Banner.hero_enabled, Banner.stories_enabled, Banner.feed_enabled) if channel == "app" else Banner.web_enabled
        stmt = (
            select(Banner)
            .where(
                Banner.is_active.is_(True),
                _visible_in_store(session),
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
        is_active: bool | None = None, has_image: bool | None = None, banner_id: int | None = None,
    ) -> tuple[list[Banner], int]:
        filters = []
        if banner_id is not None:
            filters.append(Banner.id == banner_id)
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
        stmt = (
            select(Banner, PickupPoint.city, PickupPoint.address, PickupPoint.name)
            .outerjoin(PickupPoint, Banner.store_id == PickupPoint.id)
            .where(*filters)
            .order_by(Banner.sort_order.asc(), desc(Banner.id))
        )
        result = await session.execute(stmt.offset((page - 1) * limit).limit(limit))
        banners = []
        for banner, city, address, name in result:
            banner.store_title = ", ".join(filter(None, (city, address or name))) or None
            banners.append(banner)
        if banners:
            stats = await self.click_stats(session, [banner.id for banner in banners])
            for banner in banners:
                banner.clicks = stats.get(banner.id, {"total": 0, "unique": 0})
        return banners, total

    async def get_by_id(self, *, session: AsyncSession, banner_id: int) -> Banner | None:
        stmt = select(Banner).where(Banner.id == banner_id).with_for_update().execution_options(populate_existing=True)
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
