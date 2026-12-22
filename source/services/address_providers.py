import re
from collections.abc import Iterator

import aiohttp

from source.config.settings import settings
from source.schemas.pydantic.address_search import Provider, SearchQuery, Suggestion


def configured(provider: Provider) -> bool:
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


def matches_street(query: str, row: Suggestion) -> bool:
    street = clean_city(HOUSE_SUFFIX.sub("", query).strip(" ,"))
    street = re.sub(rf"^{re.escape(clean_city(row.city))}(?:[,\s]+|$)", "", street, flags=re.I)
    words = re.findall(r"[^\W_]+", STREET_TYPE.sub(" ", street).casefold().replace("ё", "е"))
    candidate = re.findall(r"[^\W_]+", STREET_TYPE.sub(" ", row.street).casefold().replace("ё", "е"))
    if not words:
        return True
    if not candidate:
        return False
    if len(words) == 1 and all(len(w) == 1 and w.isalpha() for w in candidate[:-1]):
        candidate = candidate[-1:]
    return words == candidate or (
        words[:-1] == candidate[:-1] and len(words[-1]) >= 4
        and words[-1].isalpha() and candidate[-1].startswith(words[-1])
    )


def suggestion(city, street="", house="", building="", lon=None, lat=None) -> Suggestion:
    try:
        x, y = float(lon), float(lat)
        if not (-180 <= x <= 180 and -90 <= y <= 90 and house):
            x = y = None
    except (ValueError, TypeError):
        x = y = None
    if house and not building:
        number, block = requested_house(house)
        if block:
            house, building = number, block
    return Suggestion(city=city or "", street=street or "", house=house or "", building=building or "",
                      longitude=x, latitude=y)


def photon_rows(data: dict, cities: bool) -> Iterator[Suggestion]:
    for feature in data["features"]:
        props = feature["properties"]
        if props.get("countrycode", "").upper() != "RU":
            continue
        if cities:
            if props.get("type") in ("city", "town", "village", "locality"):
                yield suggestion(props.get("name"))
            continue
        street = props.get("street") or (props.get("name") if props.get("type") == "street" else "")
        yield suggestion(props.get("city"), street, props.get("housenumber"),
                         "", *feature["geometry"]["coordinates"][:2])


def dadata_rows(data: dict, cities: bool) -> Iterator[Suggestion]:
    for item in data["suggestions"]:
        row = item["data"]
        city = row.get("settlement") or row.get("city")
        if cities:
            yield suggestion(city)
        else:
            exact = str(row.get("qc_geo")) == "0"
            yield suggestion(city, row.get("street_with_type") or row.get("street"), row.get("house"),
                             row.get("block"), row.get("geo_lon") if exact else None, row.get("geo_lat"))


def yandex_rows(data: dict, cities: bool) -> Iterator[Suggestion]:
    for item in data["response"]["GeoObjectCollection"]["featureMember"]:
        geo = item["GeoObject"]
        meta = geo["metaDataProperty"]["GeocoderMetaData"]
        address = meta["Address"]
        if address.get("country_code") != "RU":
            continue
        parts = {part["kind"]: part["name"] for part in address["Components"]}
        if cities:
            yield suggestion(parts.get("locality"))
        else:
            coords = geo["Point"]["pos"].split() if meta.get("precision") == "exact" else []
            yield suggestion(parts.get("locality"), parts.get("street"), parts.get("house"), "", *coords)


def select_rows(rows: Iterator[Suggestion], request: SearchQuery) -> list[Suggestion]:
    city = normalized(clean_city(request.city))
    house, building = requested_house(request.query)
    items = []
    seen = set()
    for row in rows:
        if not row.city or len(row.city) > 100 or len(row.street) > 150 or len(row.house) > 50 or len(row.building) > 50:
            continue
        if request.kind == "address":
            if not row.street or (city and normalized(clean_city(row.city)) != city):
                continue
            if house and (normalized(row.house.translate(HOUSE_LETTERS)) != normalized(house)
                          or not matches_street(request.query, row)):
                continue
            if not house and row.house:
                continue
            if building and normalized(row.building) != building:
                continue
        key = tuple(map(normalized, (row.city, row.street, row.house, row.building)))
        if key not in seen:
            seen.add(key)
            items.append(row)
        if len(items) == 5:
            break
    return items


async def lookup(client: aiohttp.ClientSession, provider: Provider, request: SearchQuery) -> list[Suggestion]:
    config = settings.address_search
    cities = request.kind == "city"
    city = "" if cities else clean_city(request.city)
    query = clean_city(request.query) if cities else address_query(request.query)
    if not query:
        return []
    if query != request.query:
        request = request.model_copy(update={"query": query})
    if city and not normalized(clean_city(query)).startswith(normalized(city)):
        query = f"{city}, {query}"
    if provider == "photon":
        params = {"q": query, "countrycode": "RU", "limit": 12}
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
        payload = {"query": query, "count": 8, "to_bound": {"value": bound}}
        if cities:
            payload["from_bound"] = {"value": "city"}
        response = client.post(
            "https://suggestions.dadata.ru/suggestions/api/4_1/rs/suggest/address",
            headers={"Authorization": f"Token {config.dadata_token}"}, json=payload, allow_redirects=False,
        )
        parse = dadata_rows
    else:
        params = {"apikey": config.yandex_key, "geocode": query, "format": "json", "lang": "ru_RU", "results": 8}
        if cities:
            params["kind"] = "locality"
        response = client.get("https://geocode-maps.yandex.ru/v1/", params=params, allow_redirects=False)
        parse = yandex_rows
    async with response as result:
        result.raise_for_status()
        return select_rows(parse(await result.json(content_type=None), cities), request)
