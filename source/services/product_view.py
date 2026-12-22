from calendar import monthrange
from datetime import date, timedelta

from source.schemas.pydantic.product_view import ProductViewPeriod
from source.utils.date_range import validate_date_range


def product_view_dates(
    *, period: ProductViewPeriod, today: date, date_from: date | None = None, date_to: date | None = None,
) -> tuple[date | None, date]:
    if period == "custom":
        if date_from is None:
            raise ValueError("Укажите начальную дату")
        end = date_to or date_from
        validate_date_range(date_from=date_from, date_to=end)
        if end > today:
            raise ValueError("Выберите дату не позднее сегодняшней")
        return date_from, end
    if period == "all":
        return None, today
    if period == "today":
        return today, today
    if period == "yesterday":
        yesterday = today - timedelta(days=1)
        return yesterday, yesterday
    if period == "week":
        return today - timedelta(days=6), today

    # Период заканчивается сегодня включительно, с учётом длины каждого месяца.
    months = {"month": 1, "3m": 3, "6m": 6, "12m": 12}[period]
    year, month = divmod(today.year * 12 + today.month - 1 - months, 12)
    start = date(year, month + 1, min(today.day, monthrange(year, month + 1)[1]))
    return start + timedelta(days=1), today
