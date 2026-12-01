# Copyright (c) 2026 Daniil Apukhtin. Provided for evaluation purposes only. All rights reserved. See LICENSE.
"""Backend city -> coordinates lookup.

The user never types coordinates. The backend resolves the city name against
its own reference table, so no coordinate edge cases (antipodes, 0/0) ever
reach the API layer from user input.

Reference table covers Kazakhstan (демо-кейс): Алматы, Астана, Шымкент,
Караганда, Актобе, Тараз, Павлодар, Усть-Каменогорск, Атырау, Семей,
Костанай, Темиртау, Талдыкорган, Кокшетау, Байконур, Кызылорда, Жамбыл.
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
    "алматы": City("Алматы", 43.238949, 76.889709, "Алматы"),
    "астана": City("Астана", 51.160522, 71.470398, "Астана"),
    "нур-султан": City("Нур-Султан", 51.160522, 71.470398, "Астана"),
    "шымкент": City("Шымкент", 42.341700, 69.590100, "Туркестан"),
    "караганда": City("Караганда", 49.806720, 73.085000, "Карагандинская область"),
    "актобе": City("Актобе", 50.283916, 57.167038, "Актюбинская область"),
    "тараз": City("Тараз", 42.900000, 71.366667, "Жамбылская область"),
    "павлодар": City("Павлодар", 52.287000, 76.967000, "Павлодарская область"),
    "усть-каменогорск": City("Усть-Каменогорск", 49.971000, 82.605000, "Востчно-Казахстанская область"),
    "атырау": City("Атырау", 47.094000, 51.923000, "Атырауская область"),
    "семей": City("Семей", 49.378000, 80.408000, "Востчно-Казахстанская область"),
    "костанай": City("Костанай", 53.209000, 65.593000, "Костанайская область"),
    "темиртау": City("Темиртау", 49.991000, 72.972000, "Карагандинская область"),
    "талдыкорган": City("Талдыкорган", 45.523000, 78.724000, "Алматинская область"),
    "кокшетау": City("Кокшетау", 53.205000, 63.611000, "Северо-Казахстанская область"),
    "байконур": City("Байконур", 45.921000, 63.459000, "Кызылординская область"),
    "кызылорда": City("Кызылорда", 44.807000, 65.160000, "Кызылординская область"),
    "жамбыл": City("Жамбыл", 40.930000, 71.730000, "Жамбылская область"),
}

_ALIASES = {
    "алма": "алматы",
    "алма-ата": "алматы",
    "нур султан": "нур-султан",
    "чымкент": "шымкент",
    "карг": "караганда",
    "караг": "караганда",
    "актобинск": "актобе",
    "усть каменогорск": "усть-каменогорск",
    "осту каменогорск": "усть-каменогорск",
    "оскемен": "усть-каменогорск",
    "семейск": "семей",
    "петропавловск": "кокшетау",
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
    # "г. алматы" / "город алматы" style prefixes
    for prefix in ("г ", "г. ", "город ", "гор. "):
        if key.startswith(prefix):
            stripped = key[len(prefix):].strip()
            if stripped in CITY_TABLE:
                return CITY_TABLE[stripped]
            alias = _ALIASES.get(stripped)
            if alias:
                return CITY_TABLE[alias]
    return None


def list_cities() -> list[City]:
    return sorted(CITY_TABLE.values(), key=lambda c: c.name)
