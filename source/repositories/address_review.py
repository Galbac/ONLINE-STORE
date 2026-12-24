import logging
import re

from sqlalchemy import case, func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import SQLAlchemyError

from source.db.models.address import Address
from source.db.models.address_review import AddressReview
from source.schemas.pydantic.address_search import SearchQuery, SearchResult, Suggestion
from source.services.address_providers import HOUSE_SUFFIX, clean_city, prepare_request, requested_house, street_parts

logger = logging.getLogger(__name__)


def identity(city: str, street: str, house: str, building="", entrance="") -> dict | None:
    city, street = clean_city(city), street.strip(" ,")
    building, entrance = building or "", entrance or ""
    # Never persist the original query or free-form delivery instructions.
    if (not re.fullmatch(r"[а-яёА-ЯЁ -]{2,100}", city)
            or not re.fullmatch(r"[а-яёА-ЯЁ0-9 .-]{3,150}", street)
            or not re.search("[а-яёА-ЯЁ]{3}", street)
            or re.search(r"\d{5}|\b(?:кв|квартира|подъезд|этаж|офис|код|домофон|телефон)\b", street, re.I)
            or not re.fullmatch(r"\d{1,4}(?:[-/]\d{1,4})?[а-яёА-ЯЁ]?", house)
            or not re.fullmatch(r"\d{1,4}|", building) or not re.fullmatch(r"\d{1,3}|", entrance)):
        return None
    kind, name = street_parts(street)
    name = (kind + " " + name.strip(" .")).strip()
    key = "|".join(" ".join(s.lower().replace("ё", "е").split()) for s in (city, name, house, building, entrance))
    return dict(key=key, city=city, street=street, house=house, building=building, entrance=entrance)


def search_identity(query: SearchQuery) -> dict | None:
    if query.kind != "address":
        return None
    query = prepare_request(query)
    house, building = requested_house(query.query)
    if not house:
        return None
    city, street = query.city, HOUSE_SUFFIX.sub("", query.query).strip(" ,")
    if not city and "," in street:
        city, street = street.split(",", 1)
    if not city:
        return None
    return identity(city, street, house, building, query.entrance)


def review_identity(query: SearchQuery, result: SearchResult) -> dict | None:
    # Do not register a settlement under its parent city or a typo as an official street.
    if len(result.items) == 1 and result.items[0].requires_confirmation:
        row = result.items[0]
        return identity(row.city, row.street, row.house, row.building, query.entrance)
    return search_identity(query)


def pasted_keys(query: SearchQuery) -> list[str]:
    if query.city or query.kind != "address":
        return []
    text = prepare_request(query).query
    house, building = requested_house(text)
    if not house:
        return []
    words = clean_city(HOUSE_SUFFIX.sub("", text)).strip(" ,").split()
    keys = []
    for index in range(1, min(len(words), 5)):
        fields = identity(" ".join(words[:index]), " ".join(words[index:]), house, building, query.entrance)
        if fields:
            keys.append(fields["key"])
    return keys


async def verified(session, fields: dict | None, keys=()) -> SearchResult | None:
    stmt = select(AddressReview).where(AddressReview.verified.is_(True))
    if fields:
        row = await session.scalar(stmt.where(AddressReview.key == fields["key"]))
    else:
        rows = list(await session.scalars(stmt.where(AddressReview.key.in_(keys)).limit(2)))
        row = rows[0] if len(rows) == 1 else None
    if row is None:
        return None
    return SearchResult(local=True, items=[Suggestion(city=row.city, street=row.street, house=row.house,
                        building=row.building, latitude=row.latitude, longitude=row.longitude)])


async def record(session, fields: dict, reason: str, *, delivered=None, report=False, center=None) -> None:
    table = AddressReview
    values = dict(reason=reason, verified=False, attempts=int(delivered is None), deliveries=int(delivered is not None),
                  latitude=delivered.latitude if delivered else center[0] if center else None,
                  longitude=delivered.longitude if delivered else center[1] if center else None)
    changes = dict(updated_date=func.now(), attempts=table.attempts + values["attempts"],
                   deliveries=table.deliveries + values["deliveries"])
    if report:
        changes.update(verified=False, reason=reason)
    elif delivered:
        # Customer pins must never overwrite a reviewed point or clear a courier report.
        first = (table.deliveries == 0) & table.verified.is_(False)
        changes.update(latitude=case((first, values["latitude"]), else_=table.latitude),
                       longitude=case((first, values["longitude"]), else_=table.longitude))
    stmt = insert(table).values(**fields, **values)
    await session.execute(stmt.on_conflict_do_update(index_elements=[table.key], set_=changes))


async def record_order(session, order, *, report=False) -> bool:
    if not getattr(order, "address_id", None) or order.delivery_type != "delivery":
        return False
    address = await session.scalar(select(Address).where(
        Address.id == order.address_id, Address.user_id == order.user_id,
        Address.is_deleted.is_(False), Address.updated_date <= order.created_date))
    if address is None or (not report and (address.latitude is None or address.longitude is None)):
        return False
    done = False
    for entrance in dict.fromkeys(["", address.entrance or ""]):
        fields = identity(address.city, address.street, address.house, address.building, entrance)
        if fields:
            await record(session, fields, "Курьер сообщил об ошибке" if report else "Точка после доставки",
                         report=report, delivered=None if report else address)
            done = True
    return done


async def delivery_completed(session, order) -> None:
    if getattr(order, "address_id", None) and order.delivery_type == "delivery":
        try:
            async with session.begin_nested():
                await record_order(session, order)
        except SQLAlchemyError:
            logger.warning("Address review was skipped after delivery")
