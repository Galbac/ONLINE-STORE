from sqlalchemy import func
from sqlalchemy.sql import ColumnElement, SQLColumnExpression


_RU_UPPER = "АБВГДЕЁЖЗИЙКЛМНОПРСТУФХЦЧШЩЪЫЬЭЮЯ"
_RU_LOWER = _RU_UPPER.lower()


def normalize_search_query(query: str) -> str:
    return " ".join(query.strip().lower().split())


def search_lower(column: SQLColumnExpression[str | None]) -> ColumnElement[str]:
    # В PostgreSQL с LC_CTYPE=C функции lower и ILIKE не меняют регистр кириллицы.
    return func.lower(func.translate(column, _RU_UPPER, _RU_LOWER))


def catalog_matches(column: SQLColumnExpression[str | None], value: str) -> ColumnElement[bool]:
    literal = text_matches(column, value)
    if value.isascii() or not any(c in _RU_LOWER for c in value.lower()):
        return literal
    document = func.to_tsvector("russian", func.coalesce(search_lower(column), ""))
    return literal | document.bool_op("@@")(func.plainto_tsquery("russian", value.lower()))


def text_matches(column: SQLColumnExpression[str | None], value: str, *, prefix: bool = False) -> ColumnElement[bool]:
    if value.isascii():
        return column.istartswith(value, autoescape=True) if prefix else column.icontains(value, autoescape=True)
    normalized = search_lower(column)
    if prefix:
        return normalized.startswith(value.lower(), autoescape=True)
    return normalized.contains(value.lower(), autoescape=True)
