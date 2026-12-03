# Copyright (c) 2026 Daniil Apukhtin. Provided for evaluation purposes only. All rights reserved. See LICENSE.
"""satu.kz catalog adapter.

satu.kz is a Kazakh B2B marketplace: the same kind of source as satom, but
it covers Kazakhstan, which satom does not - satom only mirrors Russian
cities.

The site publishes its listings twice over: as JSON-LD in the page head
(`ItemList` of `Product` objects with `offers.price` and `priceCurrency`)
and as a GraphQL state embedded in the body, where every product carries its
`company` - the name and the city. Both are read from the same page, so one
request gives the whole picture.

Crawl rules, from the site's own robots.txt:

  * `Disallow: /*?` - no query string. The city filter is therefore applied
    to the data on the page, not through a URL parameter, even though
    `region_domain` would be allowed.
  * `Disallow: /search`, `/company-contacts`, `/for-you` - the category
    pages are the only ones fetched.

Contact details are not taken from here: `/company-contacts` is forbidden,
and the contacts are collected from the suppliers' own sites by the
enrichment module.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from .base import SourceAdapter, SupplierRecord

FIXTURES_PATH = (
    Path(__file__).resolve().parent.parent.parent / "fixtures" / "satu_catalog.json"
)

# The category page. No query string, ever.
# The site serves the Kazakh catalogue under /kz/ - the bare path redirects
# there. @devops measured it from the server: without the prefix the
# requests partly land on 404.
CATALOG_URL_TEMPLATE = "https://satu.kz/kz/{category}"

# The site's category slugs. The search query arrives in Russian, so the
# common food categories are mapped to the slugs the site uses. A query that
# is not in the map is used as the slug as it is - the site redirects to the
# right page when it can.
CATEGORY_SLUGS: dict[str, str] = {
    "овощи": "Ovoschi-frukty-yagody-griby",
    "овощи фрукты": "Ovoschi-frukty-yagody-griby",
    "фрукты": "Ovoschi-frukty-yagody-griby",
    "ягоды": "Ovoschi-frukty-yagody-griby",
    "мясо": "Myaso-i-myasnaya-produktsiya",
    "мясные продукты": "Myaso-i-myasnaya-produktsiya",
    "птица": "Myaso-i-myasnaya-produktsiya",
    "молочные продукты": "Molochnye-produkty",
    "молоко": "Molochnye-produkty",
    "сыр": "Molochnye-produkty",
    "бакалея": "Bakaleya",
    "бакалейные": "Bakaleya",
    "крупы": "Bakaleya",
    "мука": "Muka",
    "сахар": "Bakaleya",
    "масло": "Bakaleya",
    "хлебобулочные": "Hlebobulochnye-konditerskie-izdeliya",
    "хлеб": "Hlebobulochnye-konditerskie-izdeliya",
    "кондитерские": "Hlebobulochnye-konditerskie-izdeliya",
    "напитки": "Napitki",
    "рыба": "Ryba-svezhaya-ohlazhdennaya",
    "морепродукты": "Ryba-svezhaya-ohlazhdennaya",
    "замороженные": "Zamorozhennye-polufabrikaty",
    "полуфабрикаты": "Zamorozhennye-polufabrikaty",
    "детское питание": "Detskoe-pitanie",
    "диетические": "Dieticheskie-produkty",
    "безглютеновые": "Bezglyutenovye-produkty-pitaniya",
    "сладости": "Sladosti",
    "икра": "Ikra",
    "батончики": "Batonchiki",
    "веганские": "Veganskie-vegetarianskie-produkty",
    "вегетарианские": "Veganskie-vegetarianskie-produkty",
    "продукты питания": "Produkty-pitaniya-napitki",
}

# Paths the site's robots.txt forbids.
FORBIDDEN_PATH_MARKERS = ("/search", "/company-contacts", "/for-you")

# The JSON-LD block and the GraphQL state.
_LD_JSON_RE = re.compile(
    r'<script[^>]*type="application/ld\+json"[^>]*>(.*?)</script>', re.DOTALL
)
_COMPANY_RE = re.compile(
    r'"company":\{"id":(?P<id>\d+),"__typename":"Company",'
    r'"name":"(?P<name>[^"]*)","slug":"[^"]*",'
    r'"regionName":"(?P<region>[^"]*)"'
)
# The state links a product to its company through the chat URL, which
# carries both ids. Every product in the listing has one, including the
# ones whose JSON-LD entry has no brand.
_PRODUCT_COMPANY_RE = re.compile(
    r'report_start_chat_url":"[^"]*company_id=(?P<company>\d+)&product_id=(?P<product>\d+)'
)
_TAG_RE = re.compile(r"<[^>]+>")

# A city is matched loosely: "г. Алматы" and "Алматы" are the same place.
_CITY_NOISE = re.compile(r"^(г\.|гор\.|город|пос\.|с\.|поселок)\s*", re.IGNORECASE)


def _clean(fragment: str) -> str:
    return " ".join(_TAG_RE.sub(" ", fragment).split())


def normalise_city(value: str | None) -> str | None:
    """"г. Алматы" -> "Алматы"."""
    if not value:
        return None
    cleaned = _CITY_NOISE.sub("", value.strip())
    return cleaned or None


class SatuAdapter(SourceAdapter):
    """Fixture-backed satu.kz catalog adapter."""

    name = "satu"

    def __init__(self, fixtures_path: Path | None = None) -> None:
        self.fixtures_path = fixtures_path or FIXTURES_PATH
        self._items: list[dict[str, Any]] | None = None

    def available(self) -> bool:
        return self.fixtures_path.exists()

    def _load(self) -> list[dict[str, Any]]:
        if self._items is None:
            if not self.fixtures_path.exists():
                self._items = []
            else:
                data = json.loads(self.fixtures_path.read_text(encoding="utf-8"))
                self._items = data.get("items", []) if isinstance(data, dict) else data
        return self._items

    def search(self, query: str, city: str | None = None, limit: int = 20) -> list[SupplierRecord]:
        """Suppliers from the fixtures whose name or category matches."""
        needle = query.strip().lower()
        wanted_city = normalise_city(city)
        out: list[SupplierRecord] = []
        for item in self._load():
            haystack = f"{item.get('name', '')} {item.get('category', '')}".lower()
            if needle and needle not in haystack:
                continue
            if wanted_city:
                item_city = normalise_city(item.get("city"))
                if item_city and wanted_city.lower() not in item_city.lower():
                    continue
            out.append(self._to_record(item))
            if len(out) >= limit:
                break
        return out

    def _to_record(self, item: dict[str, Any]) -> SupplierRecord:
        price = item.get("price_from")
        try:
            price = float(price) if price is not None else None
        except (TypeError, ValueError):
            price = None
        return SupplierRecord(
            supplier_id=item.get("supplier_id") or f"satu:{item.get('id', '')}",
            name=item.get("name") or "Без названия",
            category=item.get("category"),
            city=normalise_city(item.get("city")),
            address=item.get("address"),
            website=item.get("website"),
            source=self.name,
            source_id=item.get("id"),
            price_from=price,
            price_currency=item.get("price_currency"),
            price_approximate=bool(item.get("price_approximate", True)),
            rating=item.get("rating"),
            raw=item,
        )

    @staticmethod
    def catalog_url(category: str) -> str:
        """Build a clean category URL.

        Raises UnsafeURLError for anything that would violate the site's
        crawl rules. The check happens on the raw category, before the slug
        is built: the slug regex would turn "search/ovoshchi" into
        "search-ovoshchi" and hide the forbidden path.
        """
        from ..fetching import UnsafeURLError, apply_crawl_rules

        raw = category.strip()
        for marker in FORBIDDEN_PATH_MARKERS:
            bare = marker.strip("/")
            if bare in raw.lower() or marker in raw.lower():
                raise UnsafeURLError(f"category contains a forbidden path: {category!r}")
        if "?" in raw or "#" in raw:
            raise UnsafeURLError(f"category contains a query string: {category!r}")

        slug = raw.strip("/")
        # A Russian query is mapped to the slug the site uses.
        slug = CATEGORY_SLUGS.get(slug.lower(), slug)
        url = CATALOG_URL_TEMPLATE.format(category=slug)
        return apply_crawl_rules(url, FORBIDDEN_PATH_MARKERS)


class SatuLiveAdapter(SatuAdapter):
    """Live satu.kz catalog adapter.

    Fetches a clean category URL through the SSRF-safe fetcher and parses
    the listings from the page's own structured data.
    """

    name = "satu-live"

    def __init__(self, timeout: float = 15.0) -> None:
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
        items = parse_catalog_html(html, city=city)
        return [self._to_record(item) for item in items[:limit]]


# --- HTML parsing ---------------------------------------------------------
def _price_of(offer: Any) -> tuple[float | None, str | None]:
    """The price and the currency from an offers object."""
    if not isinstance(offer, dict):
        return None, None
    raw = offer.get("price")
    price: float | None
    try:
        price = float(raw) if raw is not None else None
    except (TypeError, ValueError):
        price = None
    currency = offer.get("priceCurrency")
    return price, currency if isinstance(currency, str) and currency else None


def parse_item_list(html: str) -> list[dict[str, Any]]:
    """The products from the JSON-LD ItemList."""
    out: list[dict[str, Any]] = []
    for block in _LD_JSON_RE.findall(html):
        try:
            data = json.loads(block.strip())
        except (ValueError, json.JSONDecodeError):
            continue
        entries = data if isinstance(data, list) else [data]
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            if entry.get("@type") != "ItemList":
                continue
            for element in entry.get("itemListElement") or []:
                if not isinstance(element, dict):
                    continue
                product = element.get("item")
                if not isinstance(product, dict):
                    continue
                if product.get("@type") != "Product":
                    continue
                price, currency = _price_of(product.get("offers"))
                out.append({
                    "id": _id_from_url(product.get("url")),
                    "name": _clean(str(product.get("name") or "")),
                    "url": product.get("url"),
                    "price": price,
                    "currency": currency,
                    "brand": _brand_of(product),
                })
    return out


def _id_from_url(url: Any) -> str:
    if not isinstance(url, str):
        return ""
    match = re.search(r"/p(\d+)", url)
    return match.group(1) if match else url.rsplit("/", 1)[-1].split(".")[0]


def _brand_of(product: dict[str, Any]) -> str | None:
    brand = product.get("brand")
    if isinstance(brand, dict):
        name = brand.get("name")
        return _clean(str(name)) if name else None
    if isinstance(brand, str):
        return _clean(brand)
    return None


def parse_companies(html: str) -> dict[str, dict[str, str]]:
    """The companies from the embedded state, keyed by their id."""
    out: dict[str, dict[str, str]] = {}
    for match in _COMPANY_RE.finditer(html):
        name = _clean(match.group("name"))
        if not name:
            continue
        out[match.group("id")] = {
            "id": match.group("id"),
            "name": name,
            "city": normalise_city(match.group("region")) or "",
        }
    return out


def parse_product_companies(html: str) -> dict[str, str]:
    """Which company each product belongs to, keyed by product id."""
    out: dict[str, str] = {}
    for match in _PRODUCT_COMPANY_RE.finditer(html):
        out[match.group("product")] = match.group("company")
    return out


def parse_catalog_html(html: str, city: str | None = None) -> list[dict[str, Any]]:
    """Supplier entries from a satu.kz category page.

    The listings give the product and the price; the embedded state gives
    the company and its region. The city filter is applied to that data, not
    through a URL parameter, because the site forbids query strings.

    A product whose company cannot be found is skipped when a city is asked
    for: without a region there is nothing to match, and claiming a city we
    do not know would be inventing data.
    """
    wanted_city = normalise_city(city)
    companies = parse_companies(html)
    product_company = parse_product_companies(html)
    items = parse_item_list(html)

    out: list[dict[str, Any]] = []
    for item in items:
        product_id = item.get("id") or ""
        company_id = product_company.get(product_id)
        company = companies.get(company_id or "")
        supplier_name = (company or {}).get("name") or item.get("brand")
        supplier_city = (company or {}).get("city") or None
        if wanted_city:
            if not supplier_city:
                continue
            if wanted_city.lower() not in supplier_city.lower():
                continue
        if not supplier_name:
            continue
        out.append({
            "id": product_id,
            "name": supplier_name,
            "category": item.get("name"),
            "city": supplier_city,
            "website": item.get("url"),
            "price_from": item.get("price"),
            "price_currency": item.get("currency"),
            "price_approximate": True,
            "source": "satu",
        })
    return out


__all__ = [
    "SatuAdapter", "SatuLiveAdapter", "parse_catalog_html", "parse_item_list",
    "parse_companies", "normalise_city", "CATALOG_URL_TEMPLATE",
    "FORBIDDEN_PATH_MARKERS",
]
