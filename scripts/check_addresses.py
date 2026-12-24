"""Offline release gate. Synthetic combinations test the matcher, not physical house existence."""
import csv
from pathlib import Path

from source.schemas.pydantic.address_search import SearchQuery, Suggestion
from source.services.address_providers import select_rows

CITIES = ("Махачкала", "Кизляр", "Каспийск", "Дербент", "Буйнакск", "Хасавюрт")
STREETS = ("Победы", "Ленина", "Липовая", "Гагарина", "Садовая", "Центральная", "Мира", "Школьная")
NUMBERS = (("1", ""), ("15А", ""), ("45", ""), ("79", ""), ("15", "2"))


def reference_addresses() -> list[dict[str, str]]:
    with Path(__file__).with_name("dagestan_addresses.csv").open(encoding="utf-8") as file:
        return list(csv.DictReader(file))


def check_reference_addresses() -> int:
    records = reference_addresses()
    if len({(r["city"], r["street"], r["house"]) for r in records}) != 400:
        raise RuntimeError("Не хватает адресов Дагестана для проверки")
    for record in records:
        city, street, house = (record[k] for k in ("city", "street", "house"))
        number, _, building = house.partition(" к")
        row = Suggestion(city=city, street=street, house=number, building=building, requires_confirmation=True)
        wrong = [row.model_copy(update={"house": number + "9"}), row.model_copy(update={"city": "Чужой город"})]
        for request in (SearchQuery(city=city, query=f"{street} {house}"),
                        SearchQuery(query=f"{street}, д. {house}, {city}")):
            if select_rows(iter(wrong + [row]), request) != [row]:
                raise RuntimeError(f"Ошибка поиска {city}, {street}, {house}")
    return len(records)


def run() -> int:
    count = 0
    for city in CITIES:
        for street in STREETS:
            for house, building in NUMBERS:
                number = house + ("к" + building if building else "")
                correct = Suggestion(city=city, street="ул " + street, house=house, building=building,
                                     latitude=43, longitude=47)
                wrong = [correct.model_copy(update=diff) for diff in (
                    {"city": "Другой город"}, {"street": "пер " + street},
                    {"house": "47"}, {"house": house + "А"}, {"building": "" if building else "2"},
                )]
                for query in (SearchQuery(city=city, query="ул. " + street + " " + number),
                              SearchQuery(query=f"ул. {street}, д. {number}, {city}")):
                    if select_rows(iter(wrong + [correct]), query) != [correct]:
                        raise RuntimeError(f"Ошибка отбора адреса {city}, {street}, {number}")
                count += 1
    full = Suggestion(city="Махачкала", street="ул Абдулхакима Исмаилова", house="79",
                      latitude=42.972287, longitude=47.479736)
    for term in ("Исмаилова 79 Махачкала", "Махачкала Исмаилова 79", "Махачкала А. Исмаилова 79"):
        if select_rows(iter([full]), SearchQuery(query=term)) != [full]:
            raise RuntimeError("Не найден дом на улице Абдулхакима Исмаилова")
    settlement = Suggestion(parent_city="Махачкала", city="Альбурикент", street="Липовая", house="45")
    hint, = select_rows(iter([settlement, settlement.model_copy(update={"house": "47"})]),
                        SearchQuery(query="Махачкала Липовая 45"))
    if not hint.requires_confirmation or hint.house != "45" or hint.latitude is not None:
        raise RuntimeError("Ошибка отбора адреса в посёлке")
    return count


if __name__ == "__main__":
    print(f"Address checks passed: {check_reference_addresses()} OSM addresses, "
          f"{run()} synthetic cases and two reference addresses")
