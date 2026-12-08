# Copyright (c) 2026 Daniil Apukhtin. Provided for evaluation purposes only. All rights reserved. See LICENSE.
"""Tests for the text of a page and for the contacts read from it.

@devops ran the stand and found the facts and the contacts full of junk:

  delivery        - 75 records, every one of them 'delivery"},{"@id":"https://satu'
  service_region  - 14 records, every one of them 'напрямую'
  website         - 6019 contacts, 80 per supplier: the pictures, the
                    fonts, the third-party domains

The cause is the same in all three: the regexes ran over the raw HTML,
and the script blocks of the page hold JSON-LD and the state of the page.
"""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.enrichment import (  # noqa: E402
    MAX_CONTACTS_PER_KIND,
    extract_contacts,
)
from app.facts import extract_facts  # noqa: E402
from app.htmltext import html_to_text, strip_code  # noqa: E402


# --- the text of the page --------------------------------------------------
def test_the_script_block_is_not_part_of_the_text():
    html = '<html><body><p>Доставка по Алматы</p><script>var a = "доставка";</script></body></html>'
    text = html_to_text(html)
    assert "Доставка по Алматы" in text
    assert "var a" not in text
    assert "доставка" in text.lower()  # the visible word is still there


def test_the_style_block_is_not_part_of_the_text():
    html = '<style>.x{content:"доставка по всей России"}</style><p>Алматы</p>'
    text = html_to_text(html)
    assert "России" not in text
    assert "Алматы" in text


def test_the_json_ld_does_not_leak_into_the_text():
    html = (
        '<script type="application/ld+json">'
        '{"@type":"Product","name":"Мука","delivery":"доставка"},{"@id":"https://satu.kz"}'
        '</script><p>Цена 360 тенге</p>'
    )
    text = html_to_text(html)
    assert "@id" not in text
    assert "https://satu.kz" not in text
    assert "360" in text


def test_an_unclosed_script_does_not_take_the_page_with_it():
    html = '<p>Алматы</p><script>var x = 1;'
    text = html_to_text(html)
    assert "Алматы" in text


def test_the_tags_are_removed():
    assert html_to_text("<p>Алматы</p><div>360</div>") == "Алматы 360"


def test_the_entities_are_read():
    assert html_to_text("<p>A&nbsp;B &amp; C</p>") == "A B & C"


def test_strip_code_leaves_the_visible_text():
    html = '<script>x=1</script><p>Алматы</p>'
    assert "Алматы" in strip_code(html)
    assert "x=1" not in strip_code(html)


# --- the facts -------------------------------------------------------------
PAGE_WITH_JUNK = """
<html><head>
<script type="application/ld+json">
{"@context":"https://schema.org","@type":"Product","name":"Мука",
 "offers":{"price":"360","delivery":"delivery"},
 "description":"доставка"},{"@id":"https://satu.kz/p1"}}
</script>
<style>.a{content:"работаем по всей России"}</style>
</head><body>
<p>Сертификат ISO 22000 выдан на производство.</p>
<p>Доставка по Алматы бесплатно.</p>
<p>Работаем по Алматы и Астане.</p>
</body></html>
"""


def test_the_facts_are_not_taken_from_the_json_ld():
    """@devops: the delivery value was the JSON-LD itself."""
    facts = extract_facts(PAGE_WITH_JUNK, "https://example.kz/")
    delivery = [f for f in facts if f.kind == "delivery"]
    assert delivery
    value = delivery[0].value
    assert "@id" not in value
    assert "https://satu.kz" not in value
    assert "satu" not in value.lower()


def test_the_style_block_is_not_a_source_of_facts():
    facts = extract_facts(PAGE_WITH_JUNK, "https://example.kz/")
    regions = [f for f in facts if f.kind == "service_region"]
    for fact in regions:
        assert "России" not in fact.value


def test_the_real_facts_survive():
    facts = extract_facts(PAGE_WITH_JUNK, "https://example.kz/")
    kinds = {f.kind for f in facts}
    assert "certificate" in kinds
    assert "delivery" in kinds
    assert "service_region" in kinds


def test_a_region_name_has_to_start_with_a_capital():
    """"напрямую" is not a region."""
    from app.facts import _REGION_RE

    assert _REGION_RE.search("доставляем напрямую") is None
    assert _REGION_RE.search("Работаем по всей России") is None
    match = _REGION_RE.search("Работаем по Алматы")
    assert match is not None
    assert match.group("region") == "Алматы"


def test_the_region_may_name_several_places():
    from app.facts import _REGION_RE

    match = _REGION_RE.search("Работаем по Алматы, Астане и Алматинской области")
    assert match is not None
    assert "Алматы" in match.group("region")


# --- the contacts ----------------------------------------------------------
PAGE_WITH_LINKS = """
<html><body>
<a href="https://example.kz/contacts">Контакты</a>
<a href="https://images.example.kz/a.png">Картинка</a>
<a href="https://fonts.example.com/font.woff2">Шрифт</a>
<a href="https://other-domain.example/x">Чужой домен</a>
<a href="https://wa.me/77071234567">WhatsApp</a>
</body></html>
"""


def test_a_website_contact_is_the_suppliers_own_site():
    contacts = extract_contacts(PAGE_WITH_LINKS, "https://example.kz/")
    websites = [c.value for c in contacts if c.kind == "website"]
    assert websites == ["https://example.kz/contacts"]


def test_the_pictures_and_the_fonts_are_not_contacts():
    contacts = extract_contacts(PAGE_WITH_LINKS, "https://example.kz/")
    values = " ".join(c.value for c in contacts)
    assert "images.example.kz" not in values
    assert "fonts.example.com" not in values
    assert "other-domain.example" not in values


def test_the_whatsapp_link_is_still_found():
    """The link lives in an attribute - the tags cannot just be stripped."""
    contacts = extract_contacts(PAGE_WITH_LINKS, "https://example.kz/")
    assert any(c.kind == "whatsapp" for c in contacts)


def test_the_number_of_contacts_of_one_kind_is_limited():
    html = "<body>" + "".join(
        f'<a href="https://example.kz/p{i}">x</a>' for i in range(50)
    ) + "</body>"
    contacts = extract_contacts(html, "https://example.kz/")
    websites = [c for c in contacts if c.kind == "website"]
    assert len(websites) == MAX_CONTACTS_PER_KIND


def test_a_marketplace_page_gives_only_the_suppliers_own_pages():
    """On satu.kz only the product page and the company card are his."""
    html = (
        '<a href="https://satu.kz/kz/c344982-too-lamkor.html">Компания</a>'
        '<a href="https://satu.kz/kz/p120170200-muka.html">Товар</a>'
        '<a href="https://satu.kz/kz/Muka">Категория</a>'
        '<a href="https://satu.kz/cloud-cgi/static/x.js">Скрипт</a>'
    )
    contacts = extract_contacts(html, "https://satu.kz/kz/Muka")
    websites = sorted(c.value for c in contacts if c.kind == "website")
    assert websites == [
        "https://satu.kz/kz/c344982-too-lamkor.html",
        "https://satu.kz/kz/p120170200-muka.html",
    ]


def test_a_relative_link_to_the_card_is_found():
    html = '<a href="/kz/c344982-too-lamkor.html">Компания</a>'
    contacts = extract_contacts(html, "https://satu.kz/kz/Muka")
    websites = [c.value for c in contacts if c.kind == "website"]
    assert websites == ["https://satu.kz/kz/c344982-too-lamkor.html"]


def test_the_links_of_the_script_block_are_not_contacts():
    """The state of the page carries links that are not contacts."""
    html = (
        '<script>var state = {"url":"https://images.satu.kz/a.png"};</script>'
        '<a href="https://satu.kz/kz/c1-supplier.html">Компания</a>'
    )
    contacts = extract_contacts(html, "https://satu.kz/kz/Muka")
    websites = [c.value for c in contacts if c.kind == "website"]
    assert websites == ["https://satu.kz/kz/c1-supplier.html"]


def test_the_phone_number_is_still_found():
    html = "<p>Позвоните: +7 727 123-45-67</p>"
    contacts = extract_contacts(html, "https://example.kz/")
    phones = [c.value for c in contacts if c.kind == "phone"]
    assert phones


def test_the_email_is_still_found():
    html = "<p>Пишите: sales@example.kz</p>"
    contacts = extract_contacts(html, "https://example.kz/")
    emails = [c.value for c in contacts if c.kind == "email"]
    assert emails == ["sales@example.kz"]


# --- the structured data of the page ----------------------------------------
CARD_JSON_LD = """
<html><body>
<a href="/kz/c344982-too-lamkor.html">Компания</a>
<script type="application/ld+json">
{"@context":"https://schema.org","@type":"Organization","name":"ТОО Ламкор",
 "telephone":"+7 (707) 114-09-85","email":"29.09.76@inbox.ru",
 "address":{"@type":"PostalAddress","addressLocality":"Алматы"},
 "url":"https://satu.kz/kz/c344982-too-lamkor.html"}
</script>
</body></html>
"""


def test_the_contacts_of_the_structured_data_are_found():
    """The card of a supplier shows the telephone only after a click, but
    the structured data of the page names it."""
    contacts = extract_contacts(
        CARD_JSON_LD, "https://satu.kz/kz/c344982-too-lamkor.html",
    )
    kinds = {c.kind: c.value for c in contacts}
    assert kinds["phone"] == "+7 (707) 114-09-85"
    assert kinds["email"] == "29.09.76@inbox.ru"


def test_the_structured_data_is_parsed_as_data():
    from app.htmltext import json_ld

    entries = json_ld(CARD_JSON_LD)
    assert len(entries) == 1
    assert entries[0]["telephone"] == "+7 (707) 114-09-85"


def test_broken_structured_data_does_not_break_the_page():
    html = '<script type="application/ld+json">{not json</script><p>Алматы</p>'
    from app.htmltext import json_ld

    assert json_ld(html) == []
    assert "Алматы" in html_to_text(html)


def test_the_card_of_the_company_is_found():
    from app.enrichment import _supplier_card

    card = _supplier_card(CARD_JSON_LD, "https://satu.kz/kz/p120170200-muka.html")
    assert card == "https://satu.kz/kz/c344982-too-lamkor.html"


def test_a_page_without_a_card_gives_none():
    from app.enrichment import _supplier_card

    html = '<html><body><p>Алматы</p><a href="/kz/Muka">Категория</a></body></html>'
    assert _supplier_card(html, "https://satu.kz/kz/Muka") is None


def test_a_website_of_the_structured_data_of_another_domain_is_not_taken():
    html = (
        '<script type="application/ld+json">'
        '{"@type":"Organization","url":"https://other-domain.example/x"}'
        '</script>'
    )
    contacts = extract_contacts(html, "https://example.kz/")
    assert [c for c in contacts if c.kind == "website"] == []


# --- the card of a supplier on satu.kz --------------------------------------
def _read_card() -> str:
    path = Path(__file__).resolve().parent / "fixtures" / "satu_card.html"
    return path.read_text(encoding="utf-8")


def test_the_card_of_the_live_page_gives_the_phone_and_the_email():
    """The card as it was on the site: the telephone is in the data of the
    page, and the page itself shows it only after a click."""
    card = _read_card()
    contacts = extract_contacts(card, "https://satu.kz/kz/c344982-too-lamkor.html")
    kinds = {c.kind: c.value for c in contacts}
    assert kinds["phone"] == "+7 (707) 114-09-85"
    assert kinds["email"] == "29.09.76@inbox.ru"


def test_the_phone_and_email_from_json_ld_are_already_verified():
    """@product's rule: JSON-LD states its own fact, there is nothing for
    the LLM to confirm - these come back structured=True, verified=True,
    confidence=1.0, so the UI shows them without a verification call."""
    card = _read_card()
    contacts = extract_contacts(card, "https://satu.kz/kz/c344982-too-lamkor.html")
    by_kind = {c.kind: c for c in contacts}
    assert by_kind["phone"].structured is True
    assert by_kind["phone"].verified is True
    assert by_kind["phone"].confidence == 1.0
    assert by_kind["email"].structured is True
    assert by_kind["email"].verified is True


def test_a_website_found_via_json_ld_is_not_marked_structured():
    """Only phone/email are a fact JSON-LD states outright; a website is
    still just a link, verified by host like any other website contact."""
    card = _read_card()
    contacts = extract_contacts(card, "https://satu.kz/kz/c344982-too-lamkor.html")
    websites = [c for c in contacts if c.kind == "website"]
    assert websites
    assert all(not c.structured for c in websites)


def test_a_phone_found_by_regex_in_free_text_is_not_structured():
    html = "<p>Позвоните: +7 727 123-45-67</p>"
    contacts = extract_contacts(html, "https://example.kz/")
    phones = [c for c in contacts if c.kind == "phone"]
    assert phones
    assert all(not c.structured for c in phones)
    assert all(not c.verified for c in phones)


def test_the_card_of_the_live_page_has_no_junk_contacts():
    """Only the supplier's own pages: the card and their products."""
    card = _read_card()
    contacts = extract_contacts(card, "https://satu.kz/kz/c344982-too-lamkor.html")
    websites = [c.value for c in contacts if c.kind == "website"]
    assert websites == [
        "https://satu.kz/kz/c344982-too-lamkor.html",
        "https://satu.kz/kz/p120170200-muka-pshenichnaya-hlebopekarnaya.html",
    ]
    # No picture, no font, no third-party domain.
    for value in websites:
        assert "images.satu.kz" not in value
        assert "uaprom" not in value


def test_the_card_of_the_live_page_is_found_from_the_product_page():
    from app.enrichment import _supplier_card

    card = _supplier_card(
        _read_card(), "https://satu.kz/kz/p120170200-muka-pshenichnaya-hlebopekarnaya.html",
    )
    assert card == "https://satu.kz/kz/c344982-too-lamkor.html"


# --- the card goes by the rules of the source -------------------------------
def test_the_card_of_a_marketplace_goes_by_its_robots_rules():
    """@security: the address of the card comes from the page, so it has
    to be checked before it is fetched - satu.kz forbids a query string."""
    from app.main import robots_markers_for
    from app.adapters.satu import FORBIDDEN_PATH_MARKERS as SATU_MARKERS

    markers = robots_markers_for("https://satu.kz/kz/p120170200-muka.html")
    assert "/search" in markers
    assert markers == SATU_MARKERS


def test_the_card_of_an_ordinary_site_goes_by_the_generic_rules():
    from app.main import robots_markers_for
    from app.enrichment import FORBIDDEN_PATH_MARKERS as GENERIC

    assert robots_markers_for("https://example.kz/") == GENERIC


def test_a_card_with_a_query_string_is_not_fetched():
    """The card is refused before the request, not after it."""
    import app.enrichment as enrichment
    from app.adapters.satu import FORBIDDEN_PATH_MARKERS as SATU_MARKERS

    asked: list[str] = []

    async def fake_fetch(url, timeout=10):
        asked.append(url)
        return "<html><body><p>Алматы</p></body></html>", url

    original = enrichment.safe_fetch
    enrichment.safe_fetch = fake_fetch
    try:

        class Provider:
            async def summarize(self, prompt, slot=None):
                return "[]"

        html = ('<html><body><a href="/kz/c344982-x.html?ref=ad">'
                'Компания</a></body></html>')

        async def run():
            return await enrichment.read_supplier_site(
                "https://satu.kz/kz/p120170200-muka.html", Provider(), "s",
                markers=SATU_MARKERS,
            )

        contacts, facts, _html = asyncio.run(run())
    finally:
        enrichment.safe_fetch = original

    # The product page was fetched, the card with the query was not.
    assert asked == ["https://satu.kz/kz/p120170200-muka.html"]
