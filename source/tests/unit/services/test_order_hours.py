from datetime import datetime, time, timedelta
from types import SimpleNamespace

from source.config.settings import settings
from source.services.order_hours import order_window, slot_in_store_hours, store_schedule
from source.utils.schedule import get_default_schedule


def test_branch_hours_take_priority_and_skip_days_off():
    monday = datetime(2026, 12, 28, 8, tzinfo=settings.tz)
    branch = SimpleNamespace(schedule=get_default_schedule())
    for entry in branch.schedule[1:]:
        entry["is_day_off"] = True
    week = store_schedule(branch, SimpleNamespace(working_hours="24/7"))
    assert order_window(week, now=monday - timedelta(seconds=1)).opens_at == monday
    closing = monday.replace(hour=22)
    assert order_window(week, now=monday).closes_at == closing
    assert order_window(week, now=closing).opens_at == monday + timedelta(days=7)
    assert slot_in_store_hours(week, monday.date(), time(8), time(22))
    assert not slot_in_store_hours(week, monday.date(), time(21), time(22, 1))
    assert not slot_in_store_hours(week, monday.date() + timedelta(days=1), time(10), time(11))


def test_fallback_and_round_the_clock_hours():
    now = datetime(2026, 12, 31, 23, 59, tzinfo=settings.tz)
    defaults = SimpleNamespace(working_hours="Ежедневно 09:30–21:30")
    window = order_window(store_schedule(None, defaults), now=now)
    assert window.message == "Магазин закрыт. Откроется завтра в 09:30."
    for hours in ("Круглосуточно (24/7)", "00:00–23:59", "00:00–24:00"):
        week = store_schedule(SimpleNamespace(working_hours=hours), defaults)
        assert order_window(week, now=now).is_open
    assert order_window(store_schedule(None, None), now=now).opens_at.hour == 8
    closed = order_window(store_schedule(SimpleNamespace(working_hours="Временно закрыт"), defaults), now=now)
    assert not closed.is_open and closed.opens_at is None
