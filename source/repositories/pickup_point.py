from datetime import datetime

from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from source.config.settings import settings
from source.db.models.pickup_point import PickupPoint
from source.schemas.pydantic.delivery import AdminPickupPointCreateRequest, AdminPickupPointListQueryParams, PickupPointListQueryParams
from source.utils.search import search_lower, text_matches


class PickupPointRepository:
    async def get_by_city_and_address(
        self,
        *,
        session: AsyncSession,
        city: str,
        address: str,
    ) -> PickupPoint | None:
        result = await session.execute(
            select(PickupPoint)
            .where(
                search_lower(PickupPoint.city) == city.lower(),
                search_lower(PickupPoint.address) == address.lower(),
                PickupPoint.is_deleted.is_(False),
            )
            .limit(1),
        )
        return result.scalar_one_or_none()

    async def get_by_external_ids(self, *, session: AsyncSession, ids: set[str]) -> dict[str, PickupPoint]:
        if not ids:
            return {}
        points = await session.scalars(select(PickupPoint).where(
            PickupPoint.external_1c_id.in_(ids), PickupPoint.is_deleted.is_(False),
        ))
        return {point.external_1c_id: point for point in points}

    async def get_by_external_1c_id(
        self,
        *,
        session: AsyncSession,
        external_1c_id: str,
    ) -> PickupPoint | None:
        result = await session.execute(
            select(PickupPoint)
            .where(
                PickupPoint.external_1c_id == external_1c_id,
                PickupPoint.is_deleted.is_(False),
            )
            .limit(1),
        )
        return result.scalar_one_or_none()

    async def create(
        self,
        *,
        session: AsyncSession,
        data: AdminPickupPointCreateRequest,
    ) -> PickupPoint:
        pickup_point = PickupPoint(
            external_1c_id=data.external_1c_id,
            name=data.name,
            city=data.city,
            address=data.address,
            working_hours=data.working_hours,
            schedule=[day.model_dump() for day in data.schedule] if data.schedule else None,
            phone=data.phone,
            description=data.description,
            latitude=data.latitude,
            longitude=data.longitude,
            is_active=data.is_active,
            sort_order=data.sort_order,
        )
        session.add(pickup_point)
        await session.flush()
        await session.refresh(pickup_point)
        return pickup_point

    async def update(
        self,
        *,
        session: AsyncSession,
        pickup_point: PickupPoint,
        data: dict,
    ) -> PickupPoint:
        for field, value in data.items():
            setattr(pickup_point, field, value)
        await session.flush()
        await session.refresh(pickup_point)
        return pickup_point

    async def soft_delete(
        self,
        *,
        session: AsyncSession,
        pickup_point: PickupPoint,
        deleted_by: int,
    ) -> PickupPoint:
        pickup_point.is_deleted = True
        pickup_point.is_active = False
        pickup_point.deleted_at = datetime.now(settings.tz)
        pickup_point.deleted_by = deleted_by
        session.add(pickup_point)
        await session.flush()
        await session.refresh(pickup_point)
        return pickup_point

    async def get_by_id(self, *, session: AsyncSession, pickup_point_id: int) -> PickupPoint | None:
        result = await session.execute(select(PickupPoint).where(PickupPoint.id == pickup_point_id))
        return result.scalar_one_or_none()

    async def get_by_ids(self, *, session: AsyncSession, pickup_point_ids: list[int]) -> list[PickupPoint]:
        if not pickup_point_ids:
            return []
        result = await session.execute(select(PickupPoint).where(PickupPoint.id.in_(pickup_point_ids)))
        return list(result.scalars().all())

    async def get_active_by_id(self, *, session: AsyncSession, pickup_point_id: int) -> PickupPoint | None:
        result = await session.execute(
            select(PickupPoint).where(
                PickupPoint.id == pickup_point_id,
                PickupPoint.is_active.is_(True),
                PickupPoint.is_deleted.is_(False),
            ),
        )
        return result.scalar_one_or_none()

    async def has_active_points(self, *, session: AsyncSession) -> bool:
        result = await session.execute(
            select(func.count())
            .select_from(PickupPoint)
            .where(
                PickupPoint.is_active.is_(True),
                PickupPoint.is_deleted.is_(False),
            ),
        )
        return int(result.scalar_one()) > 0

    async def get_cities(self, *, session: AsyncSession) -> list[str]:
        city = search_lower(PickupPoint.city)
        result = await session.scalars(
            select(func.min(PickupPoint.city))
            .where(PickupPoint.is_deleted.is_(False))
            .group_by(city)
            .order_by(city),
        )
        return list(result)

    async def get_list(
        self,
        *,
        session: AsyncSession,
        query: PickupPointListQueryParams | AdminPickupPointListQueryParams,
    ) -> list[PickupPoint]:
        statement = self._base_statement(query=query)
        sort_columns = [PickupPoint.sort_order.asc()]
        if isinstance(query, AdminPickupPointListQueryParams):
            sort_columns.append(PickupPoint.name.asc())
        sort_columns.append(PickupPoint.id.asc())
        statement = statement.order_by(*sort_columns).limit(query.limit).offset(query.offset)
        result = await session.execute(statement)
        return list(result.scalars().all())

    async def count(
        self,
        *,
        session: AsyncSession,
        query: PickupPointListQueryParams | AdminPickupPointListQueryParams,
    ) -> int:
        statement = self._base_statement(query=query, count=True)
        result = await session.execute(statement)
        return int(result.scalar_one())

    def _base_statement(self, *, query: PickupPointListQueryParams | AdminPickupPointListQueryParams, count: bool = False):
        statement = select(func.count(PickupPoint.id)) if count else select(PickupPoint)
        if isinstance(query, AdminPickupPointListQueryParams):
            if not query.include_deleted:
                statement = statement.where(PickupPoint.is_deleted.is_(False))
            if query.q is not None:
                statement = statement.where(
                    or_(
                        text_matches(PickupPoint.name, query.q),
                        text_matches(PickupPoint.address, query.q),
                        text_matches(PickupPoint.city, query.q),
                    ),
                )
            if query.is_active is not None:
                statement = statement.where(PickupPoint.is_active.is_(query.is_active))
        else:
            statement = statement.where(PickupPoint.is_deleted.is_(False))
            if query.only_active:
                statement = statement.where(PickupPoint.is_active.is_(True))
        if query.city is not None:
            statement = statement.where(search_lower(PickupPoint.city) == query.city.lower())
        return statement
