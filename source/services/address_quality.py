import math
import re

from source.schemas.pydantic.address_search import CheckResult, SearchResult, Suggestion
from source.services.address_providers import STREET_TYPE, normalized, street_type

MAX_DISTANCE_M = 100


def distance(a: Suggestion, b: Suggestion) -> float:
    lat1, lat2 = map(math.radians, (a.latitude, b.latitude))
    lon = math.radians(b.longitude - a.longitude)
    h = math.sin((lat2 - lat1) / 2)**2 + math.cos(lat1) * math.cos(lat2) * math.sin(lon / 2)**2
    return 12742000 * math.asin(min(1, math.sqrt(h)))


def address_key(row: Suggestion) -> tuple[str, ...]:
    street = re.sub(r"[.,]", "", STREET_TYPE.sub(" ", row.street))
    return tuple(normalized(x) for x in (row.city, street_type(row.street) or "улица", street,
                                         row.house, row.building))


def compare(results: list[CheckResult]) -> SearchResult:
    exact = [(r.provider, item) for r in results for item in r.items if not item.requires_confirmation]
    if not exact:
        hints = [(r.provider, item) for r in results for item in r.items]
        if not hints:
            failed = all(r.status in ("error", "timeout", "limit", "unconfigured") for r in results)
            return SearchResult(issue="Поиск временно недоступен" if failed else "Дом не найден")
        provider, first = hints[0]
        rows = {}
        for _, item in hints:
            rows.setdefault(address_key(item), item)
        return SearchResult(provider=provider, items=list(rows.values())[:5],
                            issue=first.warning or "Нет подтверждённых координат")

    grouped = {}
    for _, item in exact:
        grouped.setdefault(address_key(item), []).append(item)
    items = []
    issue = ""
    for group in grouped.values():
        row = group[0]
        if any(distance(a, b) > MAX_DISTANCE_M for i, a in enumerate(group) for b in group[:i]):
            issue = "Координаты расходятся более чем на 100 м"
            row = row.model_copy(update=dict(requires_confirmation=True, warning=issue,
                                             map_center=(row.latitude, row.longitude), latitude=None, longitude=None))
        items.append(row)
    if len(items) > 1:
        issue = issue or "Несколько подходящих адресов"
        items = [item.model_copy(update={"warning": item.warning or "Проверьте название улицы и город"})
                 for item in items]
    return SearchResult(provider=exact[0][0], items=items[:5], issue=issue)
