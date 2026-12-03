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


def test_the_category_is_the_product_name():
    items = parse_catalog_html(PAGE)
    assert items[0]["category"] == "Мука пшеничная 1 кг"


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
    assert SatuLiveAdapter.catalog_url("Мясо") == (
        "https://satu.kz/kz/Myaso-i-myasnaya-produktsiya"
    )


def test_an_unknown_query_is_used_as_the_slug():
    assert SatuLiveAdapter.catalog_url("Produkty-pitaniya") == (
        "https://satu.kz/kz/Produkty-pitaniya"
    )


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
    # The offline data is one category of dried fruit and nuts.
    records = adapter.search("изюм", city="Алматы")
    assert records
    for record in records:
        assert record.source == "satu"
        assert record.city == "Алматы"
        assert record.price_from is not None
        assert record.price_currency == "KZT"


def test_the_fixture_adapter_filters_by_city():
    adapter = SatuAdapter()
    if not adapter.available():
        pytest.skip("the fixture file is not there")
    records = adapter.search("изюм", city="Астана")
    assert all(record.city == "Астана" for record in records)
