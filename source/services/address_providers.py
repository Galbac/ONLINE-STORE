import re
from collections.abc import Iterator

import aiohttp

from source.schemas.pydantic.address_search import Candidate, Provider, ReversePoint, SearchQuery, Suggestion

CITY_LIMIT = 12


def configured(provider: Provider) -> bool:
    from source.config.settings import settings
    config = settings.address_search
    return bool({"photon": config.photon_url, "dadata": config.dadata_token, "yandex": config.yandex_key}[provider].strip())


def clean_city(city: str) -> str:
    return re.sub(r"^(?:город\s+|г\.\s*|г\s+)", "", city.strip(), flags=re.I)


def normalized(text: str) -> str:
    return text.casefold().replace("ё", "е").replace(" ", "")


HOUSE_LETTERS = str.maketrans("abcehkmoptxyABCEHKMOPTXY", "авсенкмортхуАВСЕНКМОРТХУ")
DELIVERY_DETAILS = re.compile(r"[,\s;]+(?:кв(?:артира)?\.?|подъезд|этаж|офис)\s*№?\s*\d.*$", re.I)
HOUSE_SUFFIX = re.compile(
    r"(?:^|[,\s])(?:д(?:ом)?\.?\s*)?№?\s*(\d+(?:[/\-]\d+)?(?:\s*[а-яёa-z])?)"
    r"(?:,?\s*к(?:орп(?:ус)?)?\.?\s*(\d+))?\s*$", re.I,
)
STREET_TYPE = re.compile(
    r"\b(?:ул|улица|пл|площадь|пер|переулок|пр-кт|пр-т|проспект|пр-д|проезд|б-р|бульвар|"
    r"ш|шоссе|наб|набережная|туп|тупик|им|имени)\b", re.I,
)


def requested_house(query: str) -> tuple[str, str]:
    match = HOUSE_SUFFIX.search(query)
    if not match:
        return "", ""
    number = re.sub(r"^0+(?=\d)", "", match[1].replace(" ", ""))
    return number.translate(HOUSE_LETTERS), match[2] or ""


def address_query(query: str) -> str:
    query = DELIVERY_DETAILS.sub("", query).rstrip(" ,.;")
    if not HOUSE_SUFFIX.search(query):
        query = re.sub(r"([а-яё]{4,})(?=\d+[а-яёa-z]?$)", r"\1 ", query, flags=re.I)
    house, building = requested_house(query)
    if not house:
        return query
    street = HOUSE_SUFFIX.sub("", query).rstrip(" ,")
    return f"{street} {house}{'к' + building if building else ''}".strip()


def fix_layout(text: str) -> str:
    if re.search("[а-яё]", text, re.I):
        return text
    keyboard = str.maketrans("qwertyuiopasdfghjklzxcvbnm", "йцукенгшщзфывапролдячсмить")
    return re.sub("[a-z]{4,}", lambda m: m[0].lower().translate(keyboard), text, flags=re.I)


def prepare_request(request: SearchQuery) -> SearchQuery:
    if request.kind != "address":
        return request.model_copy(update={"query": fix_layout(request.query)})
    city = clean_city(fix_layout(request.city))
    text = DELIVERY_DETAILS.sub("", fix_layout(request.query)).rstrip(" ,.;")
    # A pasted address may end with the city, after the house and building.
    suffix = re.search(r"[,\s]+(?:город\s+|г\.\s*|г\s+)?([а-яё]{3,}(?:[ -][а-яё]{2,})*)$", text, re.I)
    if suffix and suffix[1].casefold() not in ("марта", "мая", "лет", "года", "октября", "февраля") and (
        not city or normalized(suffix[1]) == normalized(city)
    ):
        prefix = address_query(text[:suffix.start()])
        if requested_house(prefix)[0] and HOUSE_SUFFIX.sub("", prefix).strip():
            city = city or suffix[1]
            text = prefix
    if city:
        text = re.sub(rf"^{re.escape(city)}[,\s]+", "", clean_city(text), flags=re.I)
    return request.model_copy(update={"city": city, "query": address_query(text)})


STREET_TYPES = {
    "ул": "улица", "пл": "площадь", "пер": "переулок", "пр-кт": "проспект", "пр-т": "проспект",
    "пр-д": "проезд", "б-р": "бульвар", "ш": "шоссе", "наб": "набережная", "туп": "тупик",
}


def street_parts(text: str) -> tuple[str, str]:
    # «Набережная улица» and «улица Набережная» have the same name.
    text = re.sub(r"\b(?:им|имени)\b\.?", " ", text, flags=re.I)
    types = list(STREET_TYPE.finditer(text))
    if not types:
        return "", text
    kind = next((match for match in types if match[0].lower() not in ("набережная", "наб")), types[0])
    name = text[:kind.start()] + " " + text[kind.end():]
    if not re.search(r"\w", name):
        return "", text
    word = kind[0].lower()
    return STREET_TYPES.get(word, word), name


def matches_street(query: str, row: Suggestion, city: str = "") -> bool:
    street = clean_city(HOUSE_SUFFIX.sub("", query).strip(" ,"))
    for name in (row.parent_city, row.city):
        if not name:
            continue
        street, removed = re.subn(rf"^{re.escape(clean_city(name))}(?:[,\s]+|$)", "", street, flags=re.I)
        if removed:
            city = name
            break
    wanted_type, wanted_name = street_parts(street)
    actual_type, actual_name = street_parts(row.street)
    if wanted_type and actual_type and wanted_type != actual_type:
        return False
    words = re.findall(r"[^\W_]+", wanted_name.casefold().replace("ё", "е"))
    candidate = re.findall(r"[^\W_]+", actual_name.casefold().replace("ё", "е"))
    if not words:
        return False
    if not candidate:
        return False
    if words == candidate or (words[:-1] == candidate[:-1] and len(words[-1]) >= 4
                              and words[-1].isalpha() and candidate[-1].startswith(words[-1])):
        return True
    if (city and len(words) == len(candidate) and len(words) in (2, 3)
            and words[-1] == candidate[-1] and len(words[-1]) >= 4
            and all(w == part or (len(w) == 1 and part.startswith(w))
                    for w, part in zip(words[:-1], candidate[:-1]))):
        return True
    if len(words) != 1 or len(words[0]) < 4 or candidate[-1] != words[0]:
        return False
    if len(candidate) not in (2, 3) or not all(re.fullmatch("[а-я]+", part) for part in candidate):
        return False
    if all(len(part) == 1 for part in candidate[:-1]):
        return True
    if not city or candidate[0].endswith(("ая", "яя", "ый", "ий", "ой", "ое", "ее")):
        return False
    if len(candidate) == 3 and not candidate[1].endswith(("овича", "евича", "овны", "евны")):
        return False
    return words[0].endswith(("ова", "ева", "ина", "ына", "ского", "цкого", "енко", "вича", "идзе", "швили"))


def possible_typo(query: str, row: Suggestion) -> bool:
    # Never correct a city, a number, an initial or a street type.
    street = HOUSE_SUFFIX.sub("", query).strip(" ,")
    words = street_parts(street)[1].strip(" .").split()
    if len(words) != 1 or not re.fullmatch("[а-яё]{6,}", words[0], re.I):
        return False
    names = street_parts(row.street)[1].split()
    if not names:
        return False
    a, b = normalized(words[0]), normalized(names[-1])
    if a == b or abs(len(a) - len(b)) > 1 or a[:2] != b[:2] or a[-1] != b[-1]:
        return False
    if len(a) < len(b):
        a, b = b, a
    similar = (sum(x != y for x, y in zip(a, b)) == 1 if len(a) == len(b)
               else any(a[:i] + a[i + 1:] == b for i in range(len(a))))
    return similar and matches_street(street.replace(words[0], names[-1]) + " " + row.house, row, row.city)


def suggestion(city, street="", house="", building="", lon=None, lat=None, *,
               exact=True, parent="", title="", error="") -> Suggestion:
    center = None
    try:
        x, y = float(lon), float(lat)
        if not (-180 <= x <= 180 and -90 <= y <= 90 and house) or (x == y == 0):
            x = y = None
        elif not exact:
            center = (y, x)
            x = y = None
    except (ValueError, TypeError):
        x = y = None
    if house and not building:
        number, block = requested_house(str(house))
        if block:
            house, building = number, block
    return Suggestion(city=city or "", street=street or "", house=str(house or ""), building=str(building or ""),
                      parent_city=parent or "", longitude=x, latitude=y, map_center=center,
                      source_title=(title or "")[:500], source_error=error)


def photon_rows(data: dict, cities: bool) -> Iterator[Suggestion]:
    for feature in data["features"]:
        props = feature.get("properties") or {}
        error = "" if (props.get("countrycode") or "").upper() == "RU" else "Нет подтверждения адреса в России"
        if cities:
            if props.get("type") not in ("city", "town", "village", "locality"):
                error = error or "Не населённый пункт"
            yield suggestion(props.get("name"), error=error)
            continue
        street = props.get("street") or (props.get("name") if props.get("type") == "street" else "")
        geo = feature.get("geometry") or {}
        coords = geo.get("coordinates") or []
        lon, lat = coords[:2] if len(coords) >= 2 else (None, None)
        title = ", ".join(dict.fromkeys(
            str(props[k]) for k in ("country", "state", "city", "locality", "street", "name", "housenumber")
            if props.get(k)
        ))
        yield suggestion(props.get("city") or props.get("locality"), street, props.get("housenumber"),
                         "", lon, lat, title=title, error=error)


def dadata_rows(data: dict, cities: bool) -> Iterator[Suggestion]:
    for item in data["suggestions"]:
        row = item.get("data") or {}
        city = row.get("settlement") or row.get("city")
        error = "" if row.get("country_iso_code") in (None, "RU") else "Адрес за пределами России"
        if cities:
            yield suggestion(city, title=item.get("value"), error=error)
        else:
            parent = row.get("city") if row.get("settlement") and row.get("city") != city else ""
            yield suggestion(city, row.get("street_with_type") or row.get("street"), row.get("house"),
                             row.get("block"), row.get("geo_lon"), row.get("geo_lat"),
                             exact=str(row.get("qc_geo")) == "0", parent=parent, title=item.get("value"), error=error)


def yandex_rows(data: dict, cities: bool) -> Iterator[Suggestion]:
    for item in data["response"]["GeoObjectCollection"]["featureMember"]:
        geo = item.get("GeoObject") or {}
        meta = geo.get("metaDataProperty", {}).get("GeocoderMetaData", {})
        address = meta.get("Address") or {}
        error = "" if address.get("country_code") == "RU" else "Нет подтверждения адреса в России"
        parts = {part["kind"]: part["name"] for part in address.get("Components", [])}
        if cities:
            yield suggestion(parts.get("locality"), title=meta.get("text"), error=error)
        else:
            coords = geo.get("Point", {}).get("pos", "").split()
            lon, lat = coords if len(coords) == 2 else (None, None)
            yield suggestion(parts.get("locality"), parts.get("street"), parts.get("house"), "", lon, lat,
                             exact=meta.get("precision") == "exact", title=meta.get("text"), error=error)


def select_rows(rows: Iterator[Suggestion], request: SearchQuery,
                candidates: list[Candidate] | None = None) -> list[Suggestion]:
    request = prepare_request(request)
    city = normalized(request.city)
    house, building = requested_house(request.query) if request.kind == "address" else ("", "")
    limit = 5
    if request.kind == "city":
        limit = CITY_LIMIT
        needle = normalized(clean_city(request.query))
        rows = iter(sorted(rows, key=lambda row: normalized(clean_city(row.city)) != needle))
    accepted, hints = [], []
    seen = set()
    for row in rows:
        typo = False
        reason = row.source_error
        parent = normalized(clean_city(row.parent_city))
        nested = bool(parent and (city == parent or (not city and re.match(
            rf"^{re.escape(row.parent_city)}[,\s]", clean_city(request.query), re.I))))
        if not reason:
            if not row.city or len(row.city) > 100 or len(row.street) > 150 or len(row.house) > 50 or len(row.building) > 50:
                reason = "Неполный или слишком длинный адрес"
            elif request.kind == "address":
                if city and normalized(clean_city(row.city)) != city and not nested:
                    reason = "Другой населённый пункт"
                elif not row.street:
                    reason = "Нет улицы"
                elif house and (normalized(row.house.translate(HOUSE_LETTERS)) != normalized(house)
                                or normalized(row.building) != building):
                    reason = "Не совпадает номер дома или корпус"
                elif house and not matches_street(request.query, row, city):
                    typo = bool(city and possible_typo(request.query, row))
                    if not typo:
                        reason = "Не совпадает название или тип улицы либо населённый пункт"
                elif not house and row.house:
                    reason = "Дом не запрашивался"
                elif nested and not house:
                    reason = "Уточните населённый пункт"
        hint = bool(house and (typo or nested or row.latitude is None or row.longitude is None))
        key = tuple(map(normalized, (row.city, row.street, row.house, row.building)))
        if not reason and (key, hint) in seen:
            reason = "Адрес уже есть в списке"
        if not reason and len(hints if hint else accepted) >= limit:
            reason = f"Достигнут лимит подсказок ({limit})"
        decision = "rejected"
        if not reason:
            decision = "hint" if hint else "accepted"
            seen.add((key, hint))
            if hint:
                center = row.map_center
                if row.latitude is not None and row.longitude is not None:
                    center = (row.latitude, row.longitude)
                row = row.model_copy(update={"requires_confirmation": True, "map_center": center,
                                             "latitude": None, "longitude": None})
                reason = ("Посёлок в составе города" if nested else "Нет точных координат дома") + ". Укажите точку на карте"
                if typo:
                    reason = "Возможная опечатка в названии улицы. Проверьте адрес на карте"
                    row = row.model_copy(update={"warning": reason})
                hints.append(row)
            else:
                accepted.append(row)
        if candidates is not None:
            title = row.source_title or ", ".join(filter(None, (row.parent_city, row.city, row.street, row.house,
                                                                 "корп. " + row.building if row.building else "")))
            candidates.append(Candidate(title=title[:500] or "Без названия", decision=decision, reason=reason))
    if accepted and candidates:
        for candidate in candidates:
            if candidate.decision == "hint":
                candidate.reason = "В выдачу попал более точный адрес. " + candidate.reason
    return accepted or hints


async def lookup(client: aiohttp.ClientSession, provider: Provider, request: SearchQuery,
                 candidates: list[Candidate] | None = None) -> list[Suggestion]:
    from source.config.settings import settings
    config = settings.address_search
    request = prepare_request(request)
    cities = request.kind == "city"
    count = CITY_LIMIT if cities else 8
    city = "" if cities else request.city
    query = clean_city(request.query) if cities else request.query
    if not query:
        return []
    if city and normalized(clean_city(query)) != normalized(city):
        query = f"{city}, {query}"
    if provider == "photon":
        params = {"q": query, "countrycode": "RU", "limit": CITY_LIMIT if cities else 12}
        if cities:
            params["layer"] = "city"
        elif requested_house(query)[0]:
            params["layer"] = "house"
        else:
            params["layer"] = "street"
        response = client.get(f"{config.photon_url.rstrip('/')}/api/", params=params, allow_redirects=False)
        parse = photon_rows
    elif provider == "dadata":
        bound = "city" if cities else "house" if requested_house(query)[0] else "street"
        payload = {"query": query, "count": count, "to_bound": {"value": bound}}
        if cities:
            payload["from_bound"] = {"value": "city"}
        response = client.post(
            "https://suggestions.dadata.ru/suggestions/api/4_1/rs/suggest/address",
            headers={"Authorization": f"Token {config.dadata_token}"}, json=payload, allow_redirects=False,
        )
        parse = dadata_rows
    else:
        params = {"apikey": config.yandex_key, "geocode": query, "format": "json", "lang": "ru_RU", "results": count}
        if cities:
            params["kind"] = "locality"
        response = client.get("https://geocode-maps.yandex.ru/v1/", params=params, allow_redirects=False)
        parse = yandex_rows
    async with response as result:
        result.raise_for_status()
        return select_rows(parse(await result.json(content_type=None), cities), request, candidates)


async def reverse_lookup(client: aiohttp.ClientSession, provider: Provider, point: ReversePoint) -> list[Suggestion]:
    from source.config.settings import settings
    from source.services.address_quality import distance

    config = settings.address_search
    lat, lon = point.latitude, point.longitude
    radius = 60
    if provider == "photon":
        response = client.get(
            f"{config.photon_url.rstrip('/')}/reverse",
            params={"lat": lat, "lon": lon, "limit": 5, "layer": "house", "radius": radius / 1000},
            allow_redirects=False,
        )
        parse = photon_rows
    elif provider == "dadata":
        response = client.post(
            "https://suggestions.dadata.ru/suggestions/api/4_1/rs/geolocate/address",
            headers={"Authorization": f"Token {config.dadata_token}"},
            json={"lat": lat, "lon": lon, "radius_meters": radius, "count": 5}, allow_redirects=False,
        )
        parse = dadata_rows
    else:
        response = client.get(
            "https://geocode-maps.yandex.ru/v1/",
            params={"apikey": config.yandex_key, "geocode": f"{lon},{lat}", "kind": "house",
                    "format": "json", "lang": "ru_RU", "results": 5}, allow_redirects=False,
        )
        parse = yandex_rows
    async with response as result:
        result.raise_for_status()
        rows = parse(await result.json(content_type=None), False)
        origin = Suggestion(city="", latitude=lat, longitude=lon)
        valid = (row for row in rows if not row.source_error and row.latitude is not None
                 and row.longitude is not None and 0 < len(row.city) <= 100 and 0 < len(row.street) <= 150
                 and 0 < len(row.house) <= 50 and len(row.building) <= 50)
        nearest = min(valid, key=lambda row: distance(origin, row), default=None)
        return [nearest] if nearest and distance(origin, nearest) <= radius else []
