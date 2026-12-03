# Copyright (c) 2026 Daniil Apukhtin. Provided for evaluation purposes only. All rights reserved. See LICENSE.
"""satom catalog adapter.

satom.ru (and its regional mirrors) forbid crawling URLs with a query
string, the `/search/` path and the `/poisk/` path. Only clean catalog URLs
are fetched - see app/fetching.apply_crawl_rules().

The adapter works on fixtures like the 2GIS one, so the demo stays offline
and deterministic. The live path resolves a clean catalog URL for the query
and parses the listing with the same normaliser.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from .base import SourceAdapter, SupplierRecord

FIXTURES_PATH = Path(__file__).resolve().parent.parent.parent / "fixtures" / "satom_catalog.json"

# Paths the source forbids. Enforced before any request goes out.
FORBIDDEN_PATH_MARKERS = ("/search/", "/poisk/")

# Clean catalog URL template. No query string, ever.
CATALOG_URL_TEMPLATE = "https://satom.ru/catalog/{category}"


class SatomAdapter(SourceAdapter):
    """Fixture-backed satom catalog adapter."""

    name = "satom"
    source = "satom"
    mode = "fixture"
    # satom mirrors Russian cities only: there is no almaty.satom.ru or
    # astana.satom.ru, and the site is behind a proof-of-work a server-side
    # client cannot pass. The source works, it just has no data for the
    # region this demo searches in - which is not the same as being broken.
    reason = "no_regional_coverage"

    def __init__(self, fixtures_path: Path | None = None) -> None:
        self.fixtures_path = Path(fixtures_path or FIXTURES_PATH)
        self._items: list[dict[str, Any]] | None = None

    def _load(self) -> list[dict[str, Any]]:
        if self._items is None:
            if not self.fixtures_path.exists():
                self._items = []
            else:
                data = json.loads(self.fixtures_path.read_text(encoding="utf-8"))
                self._items = data.get("items", [])
        return self._items or []

    def available(self) -> bool:
        return self.fixtures_path.exists()

    def search(self, query: str, city: str | None = None, limit: int = 20) -> list[SupplierRecord]:
        needle = query.strip().lower()
        city_needle = city.strip().lower() if city else None
        matched = []
        for item in self._load():
            haystack = " ".join([
                item.get("name", ""),
                item.get("category", ""),
                item.get("address", ""),
                item.get("city", ""),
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
                return item
        return None

    def _record_id(self, item: dict[str, Any]) -> str:
        return f"satom:{item.get('id', '')}"

    def _to_record(self, item: dict[str, Any]) -> SupplierRecord:
        return SupplierRecord(
            supplier_id=self._record_id(item),
            name=item.get("name") or "Без названия",
            category=item.get("category"),
            city=item.get("city"),
            address=item.get("address"),
            latitude=item.get("latitude"),
            longitude=item.get("longitude"),
            phone=item.get("phone"),
            website=item.get("website"),
            source="satom",
            source_id=str(item.get("id", "")),
            price_from=item.get("price_from"),
            price_currency=item.get("price_currency"),
            price_approximate=bool(item.get("price_approximate", True)),
            contact_groups=None,
            rating=item.get("rating"),
            raw=item,
        )

    @staticmethod
    def catalog_url(category: str) -> str:
        """Build a clean catalog URL for a category.

        Raises UnsafeURLError for anything that would violate the source's
        crawl rules, so a bad category cannot turn into a forbidden URL.
        The check happens on the raw category, before the slug is built: the
        slug regex would turn "search/ovoshchi" into "search-ovoshchi" and
        hide the forbidden path.
        """
        from ..fetching import UnsafeURLError, apply_crawl_rules

        raw = category.strip().lower()
        # The markers carry a leading slash for URL paths; a bare category
        # has none, so compare against the segment without the slash too.
        for marker in FORBIDDEN_PATH_MARKERS:
            bare = marker.strip("/")
            if bare in raw or marker in raw:
                raise UnsafeURLError(f"category contains a forbidden path: {category!r}")

        slug = re.sub(r"[^a-z0-9\-]+", "-", raw) or "products"
        url = CATALOG_URL_TEMPLATE.format(category=slug)
        return apply_crawl_rules(url, FORBIDDEN_PATH_MARKERS)


class SatomLiveAdapter(SatomAdapter):
    """Live satom catalog adapter.

    Fetches a clean catalog URL through the SSRF-safe fetcher and parses the
    listing. Contact details are extracted by the enrichment module, not here.
    """

    name = "satom-live"
    source = "satom"
    mode = "live"

    def __init__(self, timeout: float = 10.0) -> None:
        super().__init__()
        self.timeout = timeout

    def available(self) -> bool:
        return True

    async def asearch(self, query: str, city: str | None = None, limit: int = 20) -> list[SupplierRecord]:
        from ..fetching import UnsafeURLError, safe_fetch

        url = self.catalog_url(query)
        try:
            html, _ = await safe_fetch(url, timeout=self.timeout)
        except UnsafeURLError:
            raise
        items = parse_catalog_html(html)
        return [self._to_record(item) for item in items[:limit]]


# --- HTML parsing ---------------------------------------------------------
_PRICE_RE = re.compile(r"(\d[\d\s ]{2,})\s*(?:₸|тг|KZT|тенге)", re.IGNORECASE)
_NAME_RE = re.compile(r'<a[^>]+class="[^"]*product-title[^"]*"[^>]*>(.*?)</a>', re.IGNORECASE | re.DOTALL)
_ADDRESS_RE = re.compile(r'<span[^>]+class="[^"]*product-address[^"]*"[^>]*>(.*?)</span>', re.IGNORECASE | re.DOTALL)
_TAG_RE = re.compile(r"<[^>]+>")


def _clean(fragment: str) -> str:
    return " ".join(_TAG_RE.sub(" ", fragment).split())


def parse_catalog_html(html: str) -> list[dict[str, Any]]:
    """Extract supplier entries from a catalog listing page."""
    items: list[dict[str, Any]] = []
    for index, match in enumerate(_NAME_RE.finditer(html)):
        name = _clean(match.group(1))
        if not name:
            continue
        tail = html[match.end():match.end() + 800]
        address_match = _ADDRESS_RE.search(tail)
        price_match = _PRICE_RE.search(tail)
        price = None
        if price_match:
            digits = re.sub(r"[^\d]", "", price_match.group(1))
            if digits:
                price = float(digits)
        items.append({
            "id": f"{index + 1}",
            "name": name,
            "address": _clean(address_match.group(1)) if address_match else None,
            "price_from": price,
            "price_currency": "KZT" if price is not None else None,
            "price_approximate": True,
        })
    return items
