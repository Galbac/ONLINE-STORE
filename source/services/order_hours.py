import re
from datetime import date, datetime, time, timedelta

from source.config.settings import settings
from source.errors.delivery import StoreHoursChangedError
from source.schemas.pydantic.delivery import OrderWindow
from source.utils.schedule import get_default_schedule, normalize_schedule


def store_schedule(point, defaults):
    for source in (point, defaults):
        week = getattr(source, "schedule", None)
        if week:
            return normalize_schedule(week)
        hours = (getattr(source, "working_hours", None) or "").strip().lower()
        if re.fullmatch(r"круглосуточно(?:\s*\(24/7\))?|24\s*/\s*7|24\s*часа", hours):
            return None
        if hours in {"магазин временно закрыт", "временно закрыт", "закрыто"}:
            return [{"is_day_off": True}] * 7
        match = re.fullmatch(
            r"(?:ежедневно\s+)?((?:[01]?\d|2[0-3]):[0-5]\d)\s*[-–—]\s*((?:[01]?\d|2[0-3]):[0-5]\d|24:00)",
            hours,
        )
        if match and match[1].zfill(5) < match[2].zfill(5):
            return [{"open_time": match[1], "close_time": match[2]}] * 7
    # Match the fallback published by /settings when neither schedule is set.
    return get_default_schedule()


def _bounds(week, day: date) -> tuple[datetime, datetime] | None:
    entry = week[day.weekday()]
    if entry.get("is_day_off"):
        return None
    midnight = datetime.combine(day, time.min, tzinfo=settings.tz)

    def at(value: str) -> datetime:
        hour, minute = map(int, value.split(":"))
        return midnight + timedelta(hours=hour, minutes=minute)

    start, end = at(entry["open_time"]), at(entry["close_time"])
    tomorrow = midnight + timedelta(days=1)
    if start == midnight and end == tomorrow - timedelta(minutes=1):
        end = tomorrow
    return (start, end) if midnight <= start < end <= tomorrow else None


def order_window(week, *, now: datetime | None = None) -> OrderWindow:
    if not week:
        return OrderWindow(is_open=True)
    now = now or datetime.now(settings.tz)
    for offset in range(8):
        day = now.date() + timedelta(days=offset)
        bounds = _bounds(week, day)
        if not bounds or now >= bounds[1]:
            continue
        start, end = bounds
        if now >= start:
            return OrderWindow(is_open=True, closes_at=end)
        when = {0: "сегодня", 1: "завтра"}.get(offset, day.strftime("%d.%m"))
        return OrderWindow(
            is_open=False, opens_at=start,
            message=f"Магазин закрыт. Откроется {when} в {start:%H:%M}.",
        )
    return OrderWindow(is_open=False, message="Магазин временно закрыт. Дата открытия пока неизвестна.")


def slot_in_store_hours(week, day: date, start: time, end: time) -> bool:
    if not week:
        return True
    bounds = _bounds(week, day)
    return bool(
        bounds and bounds[0] <= datetime.combine(day, start, tzinfo=settings.tz)
        < datetime.combine(day, end, tzinfo=settings.tz) <= bounds[1]
    )


async def requires_slot(session, delivery_settings_repository, slot_repository, method: str, store_id: int) -> bool:
    config = await delivery_settings_repository.get_settings(session=session)
    if config is not None and not config.has_time_slots:
        return False
    return await slot_repository.has_intervals(session=session, delivery_type=method, store_id=store_id)


def validate_preorder(window: OrderWindow, data) -> None:
    if window.is_open:
        if data.preorder_at is not None:
            raise StoreHoursChangedError("Магазин уже открыт. Проверьте время получения.")
        return
    if not window.opens_at:
        raise StoreHoursChangedError(window.message)
    if window.requires_slot:
        if data.delivery_time_slot_id is None or data.preorder_at is not None:
            raise StoreHoursChangedError("Магазин закрыт. Выберите доступный интервал после открытия.")
    elif (
        data.delivery_time_slot_id is not None
        or data.preorder_at != window.opens_at
        or data.delivery_date not in (None, window.opens_at.date())
    ):
        raise StoreHoursChangedError(f"{window.message} Подтвердите предзаказ на ближайшее открытие.")
