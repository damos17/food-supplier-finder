# Copyright (c) 2026 Daniil Apukhtin. Provided for evaluation purposes only. All rights reserved. See LICENSE.
"""Tests for the satu.kz adapter.

satu.kz replaces satom: satom only mirrors Russian cities, so it covered no
Kazakhstan category at all. The listings are read from the page's own
structured data - the JSON-LD ItemList and the embedded state.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.adapters.satu import (  # noqa: E402
    CATEGORY_SLUGS,
    SatuAdapter,
    SatuLiveAdapter,
    normalise_city,
    parse_catalog_html,
    parse_companies,
    parse_item_list,
    parse_product_companies,
)
from app.fetching import UnsafeURLError  # noqa: E402


# A trimmed copy of the page structure: the JSON-LD listing, the state with
# the companies and the product-company links.
PAGE = """
<html><head>
<script type="application/ld+json">
{"@context":"https://schema.org","@type":"ItemList","name":"Мука",
 "itemListElement":[
  {"@type":"ListItem","position":1,"item":{"@type":"Product",
   "name":"Мука пшеничная 1 кг","url":"https://satu.kz/p120170200-muka.html",
   "offers":{"@type":"Offer","price":"360","priceCurrency":"KZT"}}},
  {"@type":"ListItem","position":2,"item":{"@type":"Product",
   "name":"Мука ржаной 2 кг","url":"https://satu.kz/p120170201-muka.html",
   "brand":{"@type":"Brand","name":"ТОО Ламкор"},
   "offers":{"@type":"Offer","price":"600","priceCurrency":"KZT"}}},
  {"@type":"ListItem","position":3,"item":{"@type":"Product",
   "name":"Мука без бренда","url":"https://satu.kz/p120170202-muka.html",
   "offers":{"@type":"Offer","price":"100","priceCurrency":"KZT"}}}
 ]}
</script>
</head><body>
<script>
{"state":[
 {"name":"Мука пшеничная 1 кг",
  "report_start_chat_url":"https://my.satu.kz/remote/context_ads/report_start_chat?company_id=344982&product_id=120170200"},
 {"name":"Мука ржаной 2 кг",
  "report_start_chat_url":"https://my.satu.kz/remote/context_ads/report_start_chat?company_id=344982&product_id=120170201"},
 {"name":"Мука без бренда",
  "report_start_chat_url":"https://my.satu.kz/remote/context_ads/report_start_chat?company_id=873445&product_id=120170202"}
],
 "company":{"id":344982,"__typename":"Company","name":"ТОО Ламкор","slug":"too-lamkor","regionName":"г. Алматы","countryName":"Казахстан"}},
 {"company":{"id":873445,"__typename":"Company","name":"Астана Фудс","slug":"astana-foods","regionName":"г. Астана","countryName":"Казахстан"}}
}
</script>
</body></html>
"""


# --- the parsing -----------------------------------------------------------
def test_the_products_are_read_from_the_structured_data():
    items = parse_item_list(PAGE)
    assert len(items) == 3
    assert items[0]["name"] == "Мука пшеничная 1 кг"
    assert items[0]["price"] == 360.0
    assert items[0]["currency"] == "KZT"


def test_the_product_id_is_taken_from_the_url():
    items = parse_item_list(PAGE)
    assert items[0]["id"] == "120170200"


def test_the_companies_are_read_with_their_region():
    companies = parse_companies(PAGE)
    assert companies["344982"]["name"] == "ТОО Ламкор"
    assert companies["344982"]["city"] == "Алматы"
    assert companies["873445"]["city"] == "Астана"


def test_the_products_are_linked_to_their_company():
    links = parse_product_companies(PAGE)
    assert links["120170200"] == "344982"
    assert links["120170202"] == "873445"


def test_the_supplier_and_the_city_come_from_the_state():
    """The brand is missing on many listings, so the state is the source."""
    items = parse_catalog_html(PAGE)
    by_product = {i["id"]: i for i in items}
    assert by_product["120170200"]["name"] == "ТОО Ламкор"
    assert by_product["120170200"]["city"] == "Алматы"


def test_the_city_filter_keeps_only_that_city():
    items = parse_catalog_html(PAGE, city="Алматы")
    assert len(items) == 2
    assert all(item["city"] == "Алматы" for item in items)


def test_the_city_filter_works_for_another_city():
    items = parse_catalog_html(PAGE, city="Астана")
    assert len(items) == 1
    assert items[0]["name"] == "Астана Фудс"


def test_the_city_filter_needs_no_query_parameter():
    """The site forbids query strings, so the filter is applied to the data."""
    items = parse_catalog_html(PAGE, city="Алматы")
    assert all("?" not in (item["website"] or "") for item in items)


def test_a_product_without_a_company_is_skipped_when_a_city_is_asked_for():
    """Without a region there is nothing to match - and guessing is worse."""
    page = PAGE.replace(
        '"report_start_chat_url":"https://my.satu.kz/remote/context_ads/report_start_chat?company_id=873445&product_id=120170202"',
        '"report_start_chat_url":"https://my.satu.kz/remote/context_ads/report_start_chat?company_id=999999&product_id=120170202"',
    )
    items = parse_catalog_html(page, city="Алматы")
    assert all(item["id"] != "120170202" for item in items)


def test_the_price_is_kept_as_it_is():
    items = parse_catalog_html(PAGE)
    prices = {item["id"]: item["price_from"] for item in items}
    assert prices["120170200"] == 360.0
    assert prices["120170201"] == 600.0


def test_the_price_is_always_approximate():
    """A listing price is a starting price, not a quote."""
    items = parse_catalog_html(PAGE)
    assert all(item["price_approximate"] is True for item in items)


def test_the_category_is_the_category_of_the_page():
    """The category is what the page is, not the name of one product.

    The product is an offer of the supplier and has its own field, so a
    search for a category ("овощи") can match.
    """
    items = parse_catalog_html(PAGE)
    assert items[0]["category"] == "Мука"


def test_the_product_title_is_kept_apart():
    items = parse_catalog_html(PAGE)
    assert items[0]["product_title"] == "Мука пшеничная 1 кг"


# --- the crawl rules -------------------------------------------------------
def test_the_url_has_no_query_string():
    url = SatuLiveAdapter.catalog_url("овощи")
    assert "?" not in url
    assert url == "https://satu.kz/kz/Ovoschi-frukty-yagody-griby"


def test_the_url_uses_the_kz_prefix():
    """The site serves the Kazakh catalogue under /kz/ - @devops measured it."""
    url = SatuLiveAdapter.catalog_url("мука")
    assert url.startswith("https://satu.kz/kz/")


def test_a_category_with_a_query_string_is_refused():
    with pytest.raises(UnsafeURLError):
        SatuLiveAdapter.catalog_url("овощи?region_domain=almaty")


def test_the_forbidden_paths_are_refused():
    for category in ["search/овощи", "/company-contacts", "for-you"]:
        with pytest.raises(UnsafeURLError):
            SatuLiveAdapter.catalog_url(category)


def test_the_forbidden_path_is_caught_before_the_slug_is_built():
    """The slug regex would hide "search/ovoshchi" as "search-ovoshchi"."""
    with pytest.raises(UnsafeURLError):
        SatuLiveAdapter.catalog_url("search/овощи")


def test_the_russian_query_is_mapped_to_the_site_slug():
    assert SatuLiveAdapter.catalog_url("овощи") == (
        "https://satu.kz/kz/Ovoschi-frukty-yagody-griby"
    )
    assert SatuLiveAdapter.catalog_url("молочные продукты") == (
        "https://satu.kz/kz/Molochnye-produkty"
    )
    assert SatuLiveAdapter.catalog_url("напитки") == (
        "https://satu.kz/kz/Napitki"
    )


def test_every_food_category_resolves_to_its_slug():
    """Each food category of the demo reaches its own page."""
    from app.adapters.satu import FOOD_SLUGS

    for name, slugs in FOOD_SLUGS.items():
        urls = SatuLiveAdapter.catalog_urls(
            SatuLiveAdapter.slug_of(name)
        )
        assert urls == [
            f"https://satu.kz/kz/{slug}" for slug in slugs
        ], name
        # The single URL is the first page of the category.
        assert SatuLiveAdapter.catalog_url(name) == urls[0], name


def test_packaging_is_read_from_both_of_its_pages():
    """@product: packaging is named in the assignment, so it must work.

    The category lives on two pages of the site: packing materials and
    disposable tableware. The query has to reach both, not one of them.
    """
    from app.adapters.satu import FOOD_SLUGS

    assert FOOD_SLUGS["упаковка"] == (
        "Upakovochnye-materialy",
        "Odnorazovaya-posuda",
    )

    urls = SatuLiveAdapter.catalog_urls(
        SatuLiveAdapter.slug_of("упаковка")
    )
    assert urls == [
        "https://satu.kz/kz/Upakovochnye-materialy",
        "https://satu.kz/kz/Odnorazovaya-posuda",
    ]


def test_a_packaging_alias_reaches_the_same_pages():
    """The Russian names of the category lead to the same pages."""
    for query in ["упаковка", "упаковочные материалы", "тара", "одноразовая посуда"]:
        urls = SatuLiveAdapter.catalog_urls(SatuLiveAdapter.slug_of(query))
        assert urls, query


def test_only_the_food_categories_are_reachable():
    """@product cut the non-food sections out of the demo."""
    for query in ["Дом и сад", "Строительство", "Инструмент", "Мясо"]:
        with pytest.raises(UnsafeURLError):
            SatuLiveAdapter.catalog_url(query)


def test_a_non_food_category_is_refused_with_a_clear_message():
    with pytest.raises(UnsafeURLError) as excinfo:
        SatuLiveAdapter.catalog_url("Инструмент")
    assert "food category" in str(excinfo.value)


def test_the_forbidden_paths_of_the_robots_are_blocked():
    """The paths the site's robots.txt forbids never reach the site."""
    for path in [
        "search/ovoshchi", "/company-contacts", "for-you", "admin",
        "cabinet", "context/x", "remote/x", "shopping_cart",
        "images/a.png", "data/x", "upload/x",
    ]:
        with pytest.raises(UnsafeURLError):
            SatuLiveAdapter.catalog_url(path)


def test_a_query_string_is_refused():
    """The site forbids a query string - no query is ever built."""
    with pytest.raises(UnsafeURLError):
        SatuLiveAdapter.catalog_url("овощи?city=Алматы")


# --- the city names --------------------------------------------------------
def test_the_city_is_normalised():
    assert normalise_city("г. Алматы") == "Алматы"
    assert normalise_city("Астана") == "Астана"
    assert normalise_city("пос. Кокшетау") == "Кокшетау"
    assert normalise_city(None) is None
    assert normalise_city("") is None


# --- the fixtures ----------------------------------------------------------
def test_the_fixture_adapter_returns_the_offline_data():
    adapter = SatuAdapter()
    if not adapter.available():
        pytest.skip("the fixture file is not there")
    records = adapter.search("овощи", city="Алматы")
    assert records
    for record in records:
        assert record.source == "satu"
        assert record.city == "Алматы"
        assert record.price_from is not None
        assert record.price_currency == "KZT"


def test_a_search_for_a_category_finds_the_suppliers_of_that_category():
    """@qa reported that "овощи" found nothing on the stand."""
    adapter = SatuAdapter()
    if not adapter.available():
        pytest.skip("the fixture file is not there")
    records = adapter.search("овощи", city="Алматы")
    assert records
    assert all("овощи" in (record.category or "").lower() for record in records)


def test_a_search_for_a_product_finds_it():
    """A search for a product finds the supplier that sells it."""
    adapter = SatuAdapter()
    if not adapter.available():
        pytest.skip("the fixture file is not there")
    records = adapter.search("бакалея", city="Алматы")
    assert records
    assert all(
        "бакалея" in (record.category or "").lower()
        or "бакалея" in str(record.raw.get("category_ru", "")).lower()
        for record in records
    )


def test_the_fixture_has_the_six_categories_of_the_demo():
    """Only food categories - @product cut the rest out of the demo."""
    adapter = SatuAdapter()
    if not adapter.available():
        pytest.skip("the fixture file is not there")
    categories = {
        str(item.get("category_ru"))
        for item in adapter._load()
        if item.get("category_ru")
    }
    assert categories == {
        "напитки", "овощи и фрукты", "бакалея",
        "молочные продукты", "хлебобулочные", "упаковка",
    }, categories


def test_the_fixture_has_no_generic_brand_names():
    """"Собственное производство" is a label, not a supplier."""
    adapter = SatuAdapter()
    if not adapter.available():
        pytest.skip("the fixture file is not there")
    for item in adapter._load():
        name = str(item.get("name", "")).lower()
        assert "собственное производство" not in name, item
        assert "производство" not in name, item


def test_every_fixture_record_has_a_price():
    adapter = SatuAdapter()
    if not adapter.available():
        pytest.skip("the fixture file is not there")
    for item in adapter._load():
        assert item.get("price_from") is not None, item
        assert item.get("price_currency") == "KZT", item


# --- a company that sells something else ------------------------------------
PAGE_WITH_OTHER_SELLER = """
<html><head>
<script type="application/ld+json">
{"@context":"https://schema.org","@type":"ItemList","name":"Овощи",
 "itemListElement":[
  {"@type":"ListItem","position":1,"item":{"@type":"Product",
   "name":"Инжир сушёный","url":"https://satu.kz/p120170210-fig.html",
   "offers":{"@type":"Offer","price":"5800","priceCurrency":"KZT"}}},
  {"@type":"ListItem","position":2,"item":{"@type":"Product",
   "name":"Садовый инструмент","url":"https://satu.kz/p120170211-instrument.html",
   "offers":{"@type":"Offer","price":"900","priceCurrency":"KZT"}}}
 ]}
</script>
</head><body>
<script>
{"state":[
 {"name":"Инжир сушёный",
  "report_start_chat_url":"https://my.satu.kz/x?company_id=344982&product_id=120170210"},
 {"name":"Садовый инструмент",
  "report_start_chat_url":"https://my.satu.kz/x?company_id=999001&product_id=120170211"}
],
 "company":{"id":344982,"__typename":"Company","name":"DFK food","slug":"dfk",
   "regionName":"г. Алматы","countryName":"Казахстан","inTopSegment":false,
   "isService":false,"opinionStats":{"id":344982,"opinionTotal":0}}},
 {"company":{"id":999001,"__typename":"Company","name":"Protool.kz","slug":"protool",
   "regionName":"г. Алматы","countryName":"Казахстан","inTopSegment":true,
   "isService":false,"opinionStats":{"id":999001,"opinionTotal":0}}}
]}</script>
</body></html>
"""


def test_the_flag_of_the_company_is_read():
    """`inTopSegment` is the site's own mark of a company from elsewhere."""
    companies = parse_companies(PAGE_WITH_OTHER_SELLER)
    assert companies["344982"]["in_top_segment"] == "false"
    assert companies["999001"]["in_top_segment"] == "true"


def test_a_company_from_another_segment_is_not_shown():
    """A tool store among the vegetables is not a food supplier."""
    items = parse_catalog_html(PAGE_WITH_OTHER_SELLER)
    names = [item["name"] for item in items]
    assert "DFK food" in names
    assert "Protool.kz" not in names
    assert "Садовый инструмент" not in str(items)


def test_the_flag_defaults_to_false_when_the_page_has_none():
    """The older pages have no flag - nothing is dropped by accident."""
    companies = parse_companies(PAGE)
    assert all(c["in_top_segment"] == "false" for c in companies.values())


def test_a_listing_without_a_company_is_skipped():
    """A product whose company is unknown has no supplier behind it.

    The brand of the listing is not a company - it is often a generic
    label like "Собственное производство".
    """
    items = parse_catalog_html(PAGE)
    assert all(item["name"] != "Собственное производство" for item in items)
    for item in items:
        assert item["name"] in ("ТОО Ламкор", "Астана Фудс")


def test_the_fixture_adapter_filters_by_city():
    adapter = SatuAdapter()
    if not adapter.available():
        pytest.skip("the fixture file is not there")
    records = adapter.search("овощи", city="Астана")
    assert all(record.city == "Астана" for record in records)
