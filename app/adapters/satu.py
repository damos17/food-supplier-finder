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
from ..fetching import UnsafeURLError, apply_crawl_rules

FIXTURES_PATH = (
    Path(__file__).resolve().parent.parent.parent / "fixtures" / "satu_catalog.json"
)

# The category page. No query string, ever.
# The site serves the Kazakh catalogue under /kz/ - the bare path redirects
# there. @devops measured it from the server: without the prefix the
# requests partly land on 404.
CATALOG_URL_TEMPLATE = "https://satu.kz/kz/{category}"

# The site's category slugs. The search query arrives in Russian, so the
# common food categories are mapped to the slugs the site uses.
#
# The demo shows five food categories - @product cut the rest out after
# the measurement showed that most of the catalog is not food (house and
# garden, construction, tools). FOOD_SLUGS is the list of what the demo
# may show; a query that maps to nothing else is not a food category and
# is refused instead of quietly pulling a non-food section into the demo.
CATEGORY_SLUGS: dict[str, str] = {
    "овощи": "Ovoschi-frukty-yagody-griby",
    "овощи фрукты": "Ovoschi-frukty-yagody-griby",
    "овощи и фрукты": "Ovoschi-frukty-yagody-griby",
    "овощи, фрукты, ягоды, грибы": "Ovoschi-frukty-yagody-griby",
    "фрукты": "Ovoschi-frukty-yagody-griby",
    "ягоды": "Ovoschi-frukty-yagody-griby",
    "молочные продукты": "Molochnye-produkty",
    "молоко": "Molochnye-produkty",
    "сыр": "Molochnye-produkty",
    "бакалея": "Bakaleya",
    "бакалейные": "Bakaleya",
    "крупы": "Bakaleya",
    "мука": "Bakaleya",
    "сахар": "Bakaleya",
    "масло": "Bakaleya",
    "хлебобулочные": "Hlebobulochnye-konditerskie-izdeliya",
    "хлеб": "Hlebobulochnye-konditerskie-izdeliya",
    "хлебобулочные и кондитерские изделия": "Hlebobulochnye-konditerskie-izdeliya",
    "кондитерские": "Hlebobulochnye-konditerskie-izdeliya",
    "напитки": "Napitki",
    "упаковка": "Upakovochnye-materialy",
    "упаковочные материалы": "Upakovochnye-materialy",
    "тара": "Upakovochnye-materialy",
    "одноразовая посуда": "Odnorazovaya-posuda",
    "посуда": "Odnorazovaya-posuda",
    "упаковка и тара": "Upakovochnye-materialy",
}

# The five food categories the demo shows, with the slugs checked live.
# A category can live under more than one slug on the site: packaging is
# split into packing materials and disposable tableware. The value is the
# list of pages of that category, and the adapter reads them all.
FOOD_SLUGS: dict[str, tuple[str, ...]] = {
    "напитки": ("Napitki",),
    "овощи и фрукты": ("Ovoschi-frukty-yagody-griby",),
    "бакалея": ("Bakaleya",),
    "молочные продукты": ("Molochnye-produkty",),
    "хлебобулочные": ("Hlebobulochnye-konditerskie-izdeliya",),
    "упаковка": ("Upakovochnye-materialy", "Odnorazovaya-posuda"),
}

# Paths the site's robots.txt forbids.
# The paths the site's robots.txt forbids for every user agent. The
# adapter only builds /kz/{slug} URLs out of a fixed list, so it cannot
# reach them - the list is here so that a future change cannot.
FORBIDDEN_PATH_MARKERS = (
    "/search",
    "/company-contacts",
    "/for-you",
    "/account",
    "/admin",
    "/ads.txt",
    "/cabinet",
    "/context/",
    "/error/",
    "/feedback/",
    "/data/",
    "/download/",
    "/fileadmin/",
    "/files/",
    "/image/",
    "/images/",
    "/img/",
    "/opensearch.xml",
    "/opinions/create",
    "/product_opinion/create",
    "/product_view/",
    "/redirect",
    "/remote",
    "/shop_settings/",
    "/shopping_cart",
    "/social_auth/",
    "/tracker/",
    "/upload/",
    "/wa-data/",
    "/map/frame_map",
    "/order_mobile",
    "/order_v2",
    "/preview",
    "/partner_links",
)

# The JSON-LD block and the GraphQL state.
_LD_JSON_RE = re.compile(
    r'<script[^>]*type="application/ld\+json"[^>]*>(.*?)</script>', re.DOTALL
)
_COMPANY_RE = re.compile(
    r'"company":\{\s*"id":\s*(?P<id>\d+),\s*"__typename":\s*"Company",'
    r'\s*"name":\s*"(?P<name>[^"]*)",\s*"slug":\s*"[^"]*",'
    r'\s*"regionName":\s*"(?P<region>[^"]*)"'
)
# The flag lives inside the company block, which has nested objects
# (opinionStats). The block ends where the next one begins.
_COMPANY_BLOCK_RE = re.compile(
    r'"company":\{.*?(?="company":\{|\Z)', re.DOTALL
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
    # The source identity is the same in both modes: the panel shows "satu"
    # and the records carry "satu", whether the data comes from the
    # fixtures or from the site.
    source = "satu"
    mode = "fixture"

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
        """Suppliers from the fixtures whose name or category matches.

        The query is matched against the category and the product title as
        well, so a search for a category ("овощи") finds the suppliers of
        that category and a search for a product ("инжир") finds that one.
        """
        needle = query.strip().lower()
        wanted_city = normalise_city(city)
        out: list[SupplierRecord] = []
        for item in self._load():
            haystack = " ".join(str(item.get(field, "")) for field in (
                "name", "category", "category_ru", "product_title",
            )).lower()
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
            source=self.identity(),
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
        # Only the food categories of the demo are reachable. A query that
        # is not one of them does not go to a non-food section of the
        # catalog.
        allowed = {s for slugs in FOOD_SLUGS.values() for s in slugs}
        if slug not in allowed:
            raise UnsafeURLError(
                f"not a food category of the demo: {category!r}"
            )
        return SatuAdapter.catalog_urls(slug)[0]

    @staticmethod
    def slug_of(category: str) -> str:
        """The slug of a query: a Russian name is mapped to the site's own."""
        raw = category.strip().strip("/")
        return CATEGORY_SLUGS.get(raw.lower(), raw)

    @staticmethod
    def catalog_urls(slug: str) -> list[str]:
        """The pages of a category.

        Most categories live on one page. Packaging is split across two:
        packing materials and disposable tableware. Both belong to the same
        query, so both are read.
        """
        slugs = next(
            (slugs for slugs in FOOD_SLUGS.values() if slug in slugs), (slug,)
        )
        return [
            apply_crawl_rules(CATALOG_URL_TEMPLATE.format(category=s), FORBIDDEN_PATH_MARKERS)
            for s in slugs
        ]


class SatuLiveAdapter(SatuAdapter):
    """Live satu.kz catalog adapter.

    Fetches a clean category URL through the SSRF-safe fetcher and parses
    the listings from the page's own structured data.
    """

    name = "satu-live"
    source = "satu"
    mode = "live"

    def __init__(self, timeout: float = 15.0) -> None:
        super().__init__()
        self.timeout = timeout

    def available(self) -> bool:
        return True

    async def asearch(self, query: str, city: str | None = None, limit: int = 20) -> list[SupplierRecord]:
        from ..fetching import UnsafeURLError, safe_fetch

        try:
            pages = []
            for url in self.catalog_urls(self.slug_of(query)):
                html, _ = await safe_fetch(url, timeout=self.timeout)
                pages.append(html)
        except UnsafeURLError:
            raise
        items = [item for html in pages for item in parse_catalog_html(html, city=city)]
        # The query is Russian and the category on the page is in Kazakh, so
        # the Russian name travels with the record: the search matches
        # against it in both the fixture and the live mode.
        for item in items:
            item.setdefault("category_ru", query.strip().lower() or None)
        return [self._to_record(item) for item in items[:limit]]

    def _to_record(self, item: dict[str, Any]) -> SupplierRecord:
        """A supplier row. The product is kept for the offers table.

        The catalog category goes into `category` - that is the category the
        page is, and it is what a search for "овощи" must match. The name of
        the product is not a category and does not belong there.
        """
        price = item.get("price_from")
        try:
            price = float(price) if price is not None else None
        except (TypeError, ValueError):
            price = None
        supplier_id = item.get("supplier_id") or f"satu:{item.get('id', '')}"
        record = super()._to_record(item)
        # The product title travels in the raw record: it is an offer of
        # this supplier, not a property of the supplier.
        record.raw = {
            **(record.raw or {}),
            "product_title": item.get("product_title"),
            "offer_id": f"{supplier_id}:{item.get('id', '')}",
        }
        return record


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
    """The companies from the embedded state, keyed by their id.

    `in_top_segment` is the site's own flag: the company sells in the
    section it is listed in. A company with the flag set is a seller of
    something else that happens to have a listing here - a tool store
    among the vegetables, a tarp maker among the dairy.
    """
    blocks: dict[str, str] = {}
    for match in _COMPANY_BLOCK_RE.finditer(html):
        block = match.group(0)
        id_match = _COMPANY_RE.search(block)
        if not id_match:
            continue
        blocks[id_match.group("id")] = block

    out: dict[str, dict[str, str]] = {}
    for match in _COMPANY_RE.finditer(html):
        name = _clean(match.group("name"))
        if not name:
            continue
        block = blocks.get(match.group("id"), "")
        flag = re.search(r'"inTopSegment":(true|false)', block)
        out[match.group("id")] = {
            "id": match.group("id"),
            "name": name,
            "city": normalise_city(match.group("region")) or "",
            "in_top_segment": flag.group(1) if flag else "false",
        }
    return out


def parse_product_companies(html: str) -> dict[str, str]:
    """Which company each product belongs to, keyed by product id."""
    out: dict[str, str] = {}
    for match in _PRODUCT_COMPANY_RE.finditer(html):
        out[match.group("product")] = match.group("company")
    return out


def parse_catalog_html(html: str, city: str | None = None,
                       category: str | None = None) -> list[dict[str, Any]]:
    """Supplier entries from a satu.kz category page.

    The listings give the product and the price; the embedded state gives
    the company and its region. The city filter is applied to that data, not
    through a URL parameter, because the site forbids query strings.

    `category` is the category of the page, which is what a search matches
    against. The name of the product is an offer of the supplier and goes
    into `product_title`, not into the category.

    A product whose company cannot be found is skipped when a city is asked
    for: without a region there is nothing to match, and claiming a city we
    do not know would be inventing data.
    """
    wanted_city = normalise_city(city)
    companies = parse_companies(html)
    product_company = parse_product_companies(html)
    items = parse_item_list(html)
    page_category = category or page_category_of(html)

    out: list[dict[str, Any]] = []
    for item in items:
        product_id = item.get("id") or ""
        company_id = product_company.get(product_id)
        company = companies.get(company_id or "")
        # The name of the supplier is the name of the company. The brand of
        # the listing is not a company: it is often a generic label like
        # "Собственное производство" or a marketing slogan. A listing
        # whose company cannot be found has no supplier behind it and is
        # skipped - a made-up name is worse than a missing row.
        supplier_name = (company or {}).get("name")
        supplier_city = (company or {}).get("city") or None
        # The site marks a company that sells something else than the
        # section it is listed in - a tool store among the vegetables. The
        # demo is about food, so such a listing is not shown.
        if (company or {}).get("in_top_segment") == "true":
            continue
        if wanted_city:
            if not supplier_city:
                continue
            if wanted_city.lower() not in supplier_city.lower():
                continue
        if not supplier_name:
            continue
        out.append({
            "id": product_id,
            "supplier_id": f"satu:{product_id}",
            "name": supplier_name,
            "category": page_category,
            "product_title": item.get("name"),
            "city": supplier_city,
            "website": item.get("url"),
            "price_from": item.get("price"),
            "price_currency": item.get("currency"),
            "price_approximate": True,
            "source": "satu",
        })
    return out


def page_category_of(html: str) -> str | None:
    """The category the page is, from its own JSON-LD."""
    for block in _LD_JSON_RE.findall(html):
        try:
            data = json.loads(block.strip())
        except (ValueError, json.JSONDecodeError):
            continue
        entries = data if isinstance(data, list) else [data]
        for entry in entries:
            if isinstance(entry, dict) and entry.get("@type") == "ItemList":
                name = entry.get("name")
                if isinstance(name, str) and name.strip():
                    return name.strip()
    return None


__all__ = [
    "SatuAdapter", "SatuLiveAdapter", "parse_catalog_html", "parse_item_list",
    "parse_companies", "normalise_city", "CATALOG_URL_TEMPLATE",
    "FORBIDDEN_PATH_MARKERS",
]
