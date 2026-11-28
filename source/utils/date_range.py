from datetime import UTC, date, datetime, time

from source.config.settings import settings


def validate_date_range(*, date_from: date, date_to: date) -> None:
    if date_from > date_to:
        raise ValueError("Начальная дата (date_from) должна быть меньше или равна конечной дате (date_to)")
    try:
        datetime.combine(date_from, time.min, tzinfo=settings.tz).astimezone(UTC)
        datetime.combine(date_to, time.max, tzinfo=settings.tz).astimezone(UTC)
    except OverflowError as error:
        raise ValueError("Даты выходят за поддерживаемый диапазон") from error
