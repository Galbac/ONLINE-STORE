import re

from sqlalchemy import and_, false, func
from sqlalchemy.sql import ColumnElement, SQLColumnExpression


_RU_UPPER = "АБВГДЕЁЖЗИЙКЛМНОПРСТУФХЦЧШЩЪЫЬЭЮЯ"
_RU_LOWER = _RU_UPPER.lower()
_KEYBOARD = str.maketrans("qwertyuiop[]asdfghjkl;'zxcvbnm,.", "йцукенгшщзхъфывапролджэячсмитьбю")
_LOOKALIKES = str.maketrans("abcehkmoptxy", "авсенкмортху")
_LATIN = str.maketrans("abcdefghijklmnopqrstuvwxyz", "абкдефгхийклмнопкрстуввкыз")
_DIGRAPHS = {
    "shch": "щ", "sch": "щ", "zh": "ж", "kh": "х", "ts": "ц", "ch": "ч", "sh": "ш",
    "ya": "я", "yu": "ю", "yo": "йо", "iy": "ий", "yy": "ый",
}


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


def _word_variants(word: str) -> str:
    # Только буквы из проверенного запроса. Одна замена, вставка, потеря или перестановка соседних букв.
    variants = [word]
    if len(word) >= 4:
        letter = "[а-яa-z]"
        for i in range(len(word)):
            left, right = word[:i], word[i + 1:]
            variants.append(left + letter + "?" + right)
            variants.append(left + letter + word[i:])
            if right:
                variants.append(left + right[0] + word[i] + right[1:])
        variants.append(word + letter)
    return "(" + "|".join(variants) + ")"


def _word_pattern(word: str, *, prefix: bool) -> str:
    pattern = _word_variants(word)
    if prefix:
        # У неполного слова разрешаем лишь замену внутри префикса.
        # Удаление буквы превращало «молко» в «моло» и находило весь молочный раздел.
        if len(word) >= 4:
            starts = "|".join(word[:i] + "[а-яa-z]" + word[i + 1:] for i in range(1, len(word) - 1))
            pattern = f"({pattern}|({starts})[а-яa-z]+)"
        else:
            pattern += "[а-яa-z]*"
    # Смена числа у существительных не расходует единственную опечатку в основе.
    if re.fullmatch("[а-я]{4,}[аояеыи]", word):
        endings = "[ыи]" if word[-1] in "аояе" else "[аояе]"
        pattern = "(" + pattern + "|" + _word_variants(word[:-1]) + endings + ")"
    return pattern


def _spellings(word: str) -> list[str]:
    if re.fullmatch("[а-яa-z]+", word) and not word.isascii():
        return list(dict.fromkeys((word, word.translate(_LOOKALIKES))))
    if len(word) < 3 or not re.search("[a-z]", word):
        return [word] if re.fullmatch("[a-z]+", word) else []
    keyboard = word.translate(_KEYBOARD)
    if not re.fullmatch("[а-я]+", keyboard):
        return []
    if not word.isalpha():
        return [keyboard]
    latin = word
    for letters, replacement in _DIGRAPHS.items():
        latin = latin.replace(letters, replacement)
    return list(dict.fromkeys((word, keyboard, latin.translate(_LATIN))))


def typo_matches(
    column: SQLColumnExpression[str | None], value: str, *, allow_prefix: bool = True,
) -> ColumnElement[bool]:
    words = normalize_search_query(value).replace("ё", "е").split()
    if not 1 <= len(words) <= 6 or not any(re.search("[а-яa-z]{3}", word) for word in words):
        return false()
    patterns = []
    for index, word in enumerate(words):
        if len(word) > 20:
            return false()
        if re.fullmatch(r"[0-9]+([.,][0-9]+)?%?", word):
            number = word.rstrip("%").replace(",", ".").replace(".", "[.,]")
            patterns.append("(^|[^0-9])" + number + "([^0-9]|$)")
            continue
        variants = _spellings(word)
        if not variants:
            return false()
        prefix = allow_prefix and index == len(words) - 1 and len(word) >= 2
        choices = "|".join(_word_pattern(v, prefix=prefix) for v in variants)
        patterns.append("(^|[^а-яa-z0-9])(" + choices + ")([^а-яa-z0-9]|$)")
    document = func.replace(search_lower(column), "ё", "е")
    return and_(*(document.regexp_match(pattern) for pattern in patterns))
