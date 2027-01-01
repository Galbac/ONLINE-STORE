from datetime import date

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from source.db.models.delivery_time_slot import DeliveryTimeSlot
from source.utils.delivery import get_weekday


class DeliveryTimeSlotRepository:
    async def get_configured_types(self, *, session: AsyncSession) -> set[str]:
        # Disabled intervals still represent a schedule, not permission to order without one.
        result = await session.execute(select(DeliveryTimeSlot.delivery_type).distinct())
        return set(result.scalars())

    async def has_intervals(self, *, session: AsyncSession, delivery_type: str, store_id: int) -> bool:
        point = DeliveryTimeSlot.pickup_point_id
        scope = point.is_(None) if delivery_type == "delivery" else or_(point.is_(None), point == store_id)
        # A disabled schedule must not allow orders without an interval.
        query = select(DeliveryTimeSlot.id).where(DeliveryTimeSlot.delivery_type == delivery_type, scope)
        return bool(await session.scalar(select(query.exists())))

    async def get_by_id(self, *, session: AsyncSession, slot_id: int, for_update: bool = False) -> DeliveryTimeSlot | None:
        statement = select(DeliveryTimeSlot).where(DeliveryTimeSlot.id == slot_id)
        if for_update:
            statement = statement.with_for_update()
        result = await session.execute(statement)
        return result.scalar_one_or_none()

    async def get_by_ids(self, *, session: AsyncSession, slot_ids: list[int]) -> list[DeliveryTimeSlot]:
        if not slot_ids:
            return []
        result = await session.execute(select(DeliveryTimeSlot).where(DeliveryTimeSlot.id.in_(slot_ids)))
        return list(result.scalars().all())

    async def get_by_day(
        self,
        *,
        session: AsyncSession,
        date_: date,
        delivery_type: str,
        pickup_point_id: int | None = None,
    ) -> list[DeliveryTimeSlot]:
        weekday = str(get_weekday(date_))
        statement = (
            select(DeliveryTimeSlot)
            .where(
                DeliveryTimeSlot.delivery_type == delivery_type,
                DeliveryTimeSlot.weekdays.like(f"%{weekday}%"),
            )
            .order_by(DeliveryTimeSlot.start_time.asc(), DeliveryTimeSlot.sort_order.asc())
        )
        if delivery_type == "pickup":
            statement = statement.where(
                or_(
                    DeliveryTimeSlot.pickup_point_id.is_(None),
                    DeliveryTimeSlot.pickup_point_id == pickup_point_id,
                ),
            )
        else:
            statement = statement.where(DeliveryTimeSlot.pickup_point_id.is_(None))

        result = await session.execute(statement)
        return list(result.scalars().all())
