from decimal import Decimal
from unittest.mock import AsyncMock

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from scripts.seed_db import seed_settings
from source.db.models.delivery_settings import DeliverySettings
from source.db.models.store_settings import StoreSettings
from source.utils.schedule import format_schedule_summary, get_default_schedule


@pytest.mark.asyncio
async def test_new_demo_settings_use_the_mapped_threshold_and_schedule_summary():
    session = AsyncMock(spec=AsyncSession)
    session.scalar.return_value = None
    await seed_settings(session)
    records = {type(call.args[0]): call.args[0] for call in session.add.call_args_list}
    store = records[StoreSettings]
    assert store.working_hours == format_schedule_summary(store.schedule)
    assert records[DeliverySettings].free_from_amount == Decimal("3000.00")


@pytest.mark.asyncio
async def test_reseed_preserves_weekly_hours_and_updates_the_persisted_threshold():
    schedule = get_default_schedule()
    schedule[0].update(open_time="11:00", close_time="19:00")
    store = StoreSettings(schedule=schedule, working_hours="Круглосуточно")
    delivery = DeliverySettings(free_from_amount=Decimal("9500.00"))
    session = AsyncMock(spec=AsyncSession)
    session.scalar.side_effect = [store, delivery, None]
    await seed_settings(session)
    assert store.schedule[0]["open_time"] == "11:00"
    assert store.working_hours == format_schedule_summary(schedule)
    assert delivery.free_from_amount == Decimal("3000.00")
