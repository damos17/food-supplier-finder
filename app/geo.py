"""Backend city -> coordinates lookup.

The user never types coordinates. The backend resolves the city name against
its own reference table, so no coordinate edge cases (antipodes, 0/0) ever
reach the API layer from user input.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class City:
    name: str
    latitude: float
    longitude: float
    region: str | None = None


# Curated reference table. Extend via app/city_reference.json.
CITY_TABLE: dict[str, City] = {
    "москва": City("Москва", 55.755825, 37.617298, "Москва"),
    "санкт-петербург": City("Санкт-Петербург", 59.934280, 30.335099, "Санкт-Петербург"),
    "новосибирск": City("Новосибирск", 55.0084, 82.9357, "Новосибирская область"),
    "екатеринбург": City("Екатеринбург", 56.8389, 60.6057, "Свердловская область"),
    "казань": City("Казань", 55.7963, 49.1088, "Республика Татарстан"),
    "нижний новгород": City("Нижний Новгород", 56.2965, 43.9361, "Нижегородская область"),
    "челябинск": City("Челябинск", 55.1644, 61.4368, " Челябинская область"),
    "краснодар": City("Краснодар", 45.0358, 38.9753, "Краснодарский край"),
    "воронеж": City("Воронеж", 51.6720, 39.1843, "Воронежская область"),
    "пермь": City("Пермь", 58.0105, 56.2502, "Пермский край"),
}

_ALIASES = {
    "мск": "москва",
    "спб": "санкт-петербург",
    "спб.": "санкт-петербург",
    "петербург": "санкт-петербург",
    "санкт петербург": "санкт-петербург",
    "питер": "санкт-петербург",
    "нт": "новосибирск",
    "екб": "екатеринбург",
    "кбр": "краснодар",
    "нн": "нижний новгород",
    "челяба": "челябинск",
}


def normalize(city_name: str) -> str:
    return " ".join(city_name.strip().lower().split())


def resolve_city(city_name: str) -> City | None:
    """Resolve a city name to coordinates. Returns None if unknown."""
    key = normalize(city_name)
    if not key:
        return None
    if key in CITY_TABLE:
        return CITY_TABLE[key]
    alias = _ALIASES.get(key)
    if alias:
        return CITY_TABLE[alias]
    # "г. москва" / "город москва" style prefixes
    for prefix in ("г ", "г. ", "город ", "гор. "):
        if key.startswith(prefix):
            stripped = key[len(prefix):]
            if stripped in CITY_TABLE:
                return CITY_TABLE[stripped]
            alias = _ALIASES.get(stripped)
            if alias:
                return CITY_TABLE[alias]
    return None


def list_cities() -> list[City]:
    return sorted(CITY_TABLE.values(), key=lambda c: c.name)
