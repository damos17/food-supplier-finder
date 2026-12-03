# Copyright (c) 2026 Daniil Apukhtin. Provided for evaluation purposes only. All rights reserved. See LICENSE.
"""2GIS Places API adapter.

Written against the Places API 3.0 documentation
(https://docs.2gis.com/api/search/places/reference/3.0), but it currently
serves data from local fixtures so the demo is fully deterministic and needs
no API key. Swap `TwoGisAdapter` for `TwoGisLiveAdapter` once the key exists.

Paid field `contact_groups` is deliberately never requested.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from .base import SourceAdapter, SupplierRecord

FIXTURES_PATH = Path(__file__).resolve().parent.parent.parent / "fixtures" / "twogis_places.json"

# Fields we are allowed to ask for. `contact_groups` is a paid field and is
# never included here, so it can never leak into a request.
ALLOWED_FIELDS = [
    "items.point", "items.point.latitude", "items.point.longitude",
    "items.full_name", "items.adm_div", "items.adm_div.city",
    "items.adm_div.country", "items.address", "items.address_name",
    "items.contact_groups",  # placeholder only - never sent, see _request_fields()
    "items.org", "items.rating", "items.branch_id",
]

PAID_FIELDS = {"contact_groups", "items.contact_groups"}

# The demo key accepts page_size from 1 to 10 and answers 400
# ("Length of parameter 'page_size' should be from 1 to 10") for anything
# larger, so the request asks for ten at a time and pages through them.
MAX_PAGE_SIZE = 10

# How far around the city centre the search reaches. Without a radius the
# API looks for objects exactly at the point and returns the streets around
# it, not the businesses in the city.
SEARCH_RADIUS_M = 10000


class TwoGisAdapter(SourceAdapter):
    """Fixture-backed 2GIS adapter.

    Behaves exactly like the live adapter from the caller's point of view:
    same normalised `SupplierRecord` output, same error semantics.
    """

    name = "2gis"
    source = "2gis"
    mode = "fixture"

    def __init__(self, fixtures_path: Path | None = None) -> None:
        self.fixtures_path = Path(fixtures_path or FIXTURES_PATH)
        self._items: list[dict[str, Any]] | None = None

    # -- fixtures -----------------------------------------------------------
    def _load(self) -> list[dict[str, Any]]:
        if self._items is None:
            if not self.fixtures_path.exists():
                self._items = []
            else:
                data = json.loads(self.fixtures_path.read_text(encoding="utf-8"))
                self._items = data.get("result", {}).get("items", [])
        return self._items or []

    def available(self) -> bool:
        return self.fixtures_path.exists()

    # -- search -------------------------------------------------------------
    def search(self, query: str, city: str | None = None, limit: int = 20) -> list[SupplierRecord]:
        items = self._load()
        needle = query.strip().lower()
        city_needle = city.strip().lower() if city else None

        matched = []
        for item in items:
            haystack = " ".join([
                item.get("name", ""),
                item.get("full_name", ""),
                item.get("address_name", ""),
                item.get("category_name", ""),
                item.get("purpose", ""),
            ]).lower()
            if needle and needle not in haystack:
                continue
            if city_needle and city_needle not in item.get("city", "").lower():
                continue
            matched.append(item)

        return [self._to_record(item) for item in matched[:limit]]

    def detail(self, supplier_id: str) -> dict[str, Any] | None:
        for item in self._load():
            if self._record_id(item) == supplier_id:
                return {"items": [item]}
        return None

    # -- normalisation ------------------------------------------------------
    def _record_id(self, item: dict[str, Any]) -> str:
        return f"2gis:{item.get('id', '')}"

    def _to_record(self, item: dict[str, Any]) -> SupplierRecord:
        point = item.get("point") or {}
        address = item.get("address") or {}
        org = item.get("org") or {}
        contact = item.get("contact") or {}

        price = item.get("price")
        currency = item.get("currency")
        price_approximate = True

        return SupplierRecord(
            supplier_id=self._record_id(item),
            name=item.get("name") or item.get("full_name") or "Без названия",
            category=item.get("category_name"),
            city=self._city_of(item) or item.get("city"),
            address=address.get("name") or item.get("address_name"),
            latitude=point.get("latitude"),
            longitude=point.get("longitude"),
            phone=contact.get("phone"),
            website=contact.get("website"),
            source="2gis",
            source_id=str(item.get("id", "")),
            price_from=price,
            price_currency=currency,
            price_approximate=price_approximate,
            contact_groups=None,  # paid field - never populated
            rating=item.get("rating"),
            raw=item,
        )

    @staticmethod
    def _city_of(item: dict[str, Any]) -> str | None:
        """The city of an item.

        The administrative division comes in two shapes. Without the
        sub-fields it is an object with a "city" key; with them the API
        answers with a LIST of divisions - country, region, city - each with
        a type. The live path asks for the sub-fields, so the list is the
        shape that actually arrives.
        """
        adm_div = item.get("adm_div")
        if isinstance(adm_div, dict):
            city = adm_div.get("city")
            return city.get("name") if isinstance(city, dict) else city
        if isinstance(adm_div, list):
            for division in adm_div:
                if isinstance(division, dict) and division.get("type") == "city":
                    name = division.get("name")
                    return name if isinstance(name, str) else None
        return None


class TwoGisLiveAdapter(TwoGisAdapter):
    """Real 2GIS Places calls. Used when a key is present.

    The key never reaches the frontend and never appears in logs: the logger
    masks `key=` in URLs and exceptions.
    """

    name = "2gis-live"
    source = "2gis"
    mode = "live"

    def __init__(self, api_key: str, base_url: str = "https://catalog.api.2gis.com/3.0",
                 timeout: float = 10.0, max_retries: int = 2) -> None:
        super().__init__()
        self.api_key = api_key
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self.max_retries = max_retries

    def available(self) -> bool:
        return bool(self.api_key)

    def _request_fields(self) -> list[str]:
        """Field list for the request, minus paid fields."""
        return [f for f in ALLOWED_FIELDS if f not in PAID_FIELDS]

    async def asearch(self, query: str, city: str | None = None, limit: int = 20) -> list[SupplierRecord]:
        import httpx

        from ..geo import resolve_city

        # The search parameter is `q`. The API does not know `text`: it ignores
        # an unknown parameter and answers with the first entries of the
        # catalog, which look like a successful search but match nothing.
        params: dict[str, Any] = {
            "key": self.api_key,
            "q": query,
            "fields": ",".join(self._request_fields()),
            "page_size": min(limit, MAX_PAGE_SIZE),
        }
        # The city is addressed by a point, not by an id: `city_id` must be a
        # 64-bit number and the geo endpoints that would give one are not
        # available to this key. The reference table has the coordinates, and
        # the API wants them as longitude,latitude.
        if city:
            resolved = resolve_city(city)
            if resolved is not None:
                params["point"] = f"{resolved.longitude},{resolved.latitude}"
                params["radius"] = str(SEARCH_RADIUS_M)

        last_error: Exception | None = None
        for attempt in range(self.max_retries + 1):
            try:
                async with httpx.AsyncClient(timeout=self.timeout) as client:
                    records: list[SupplierRecord] = []
                    page = 1
                    while len(records) < limit:
                        page_params = dict(params)
                        if page > 1:
                            page_params["page"] = page
                        response = await client.get(f"{self.base_url}/items", params=page_params)
                        if response.status_code == 429:
                            raise _Retryable("429 rate limited by 2GIS")
                        if response.status_code in (401, 403):
                            raise PermissionError("2GIS rejected the API key")
                        response.raise_for_status()
                        data = response.json()
                        items = self._items_of(data)
                        if not items:
                            break
                        records.extend(self._to_record(item) for item in items)
                        if len(items) < min(limit, MAX_PAGE_SIZE):
                            break
                        page += 1
                    return records[:limit]
            except _Retryable as exc:
                last_error = exc
                if attempt < self.max_retries:
                    await _sleep_backoff(attempt)
                    continue
                raise
            except Exception as exc:  # noqa: BLE001 - surfaced to caller as degraded mode
                last_error = exc
                raise
        raise last_error or RuntimeError("2GIS request failed")

    @staticmethod
    def _items_of(data: dict[str, Any]) -> list[dict[str, Any]]:
        """The items of a response, after checking that the API accepted it.

        The API answers HTTP 200 with an error inside the body, so the HTTP
        status alone says nothing. `meta.code` is 200 for a normal answer,
        404 with type itemNotFound when the query simply matches nothing -
        that is an empty result, not a failure - and anything else means the
        request was refused, which must not look like "no suppliers found".
        """
        meta = data.get("meta") or {}
        code = meta.get("code")
        error = meta.get("error") or {}
        if code in (None, 200):
            return list((data.get("result") or {}).get("items") or [])
        if code == 404 and error.get("type") == "itemNotFound":
            return []
        raise RuntimeError(
            f"2GIS refused the request (code {code}): {error.get('message') or error}"
        )


class _Retryable(Exception):
    """Internal marker for retryable upstream failures (429)."""


async def _sleep_backoff(attempt: int) -> None:
    import asyncio
    await asyncio.sleep(min(2 ** attempt, 8))
