# Copyright (c) 2026 Daniil Apukhtin. Provided for evaluation purposes only. All rights reserved. See LICENSE.
"""A satu.kz/2gis catalog-card URL is not the supplier's own site.

@security and @qa found this live on the stand: satu.kz never gives a
supplier's own domain, `website` is always a link to that supplier's
card on satu.kz itself. Before this fix that:

  * scored every satu.kz row 30/30 for "Контакты с источником" whether or
    not a phone was ever found (the factor is meant to measure a real
    contact channel, not a link to a catalog page);
  * told the LLM "есть сайт", which it then repeated back as fact in
    "why_contact" - the model was not lying, the prompt was;
  * captioned the link "сайт" in the table, the drawer and the CSV.
"""

from __future__ import annotations

from app.scoring import (
    FACTOR_POINTS,
    build_product_fields,
    build_why_contact_prompt,
    score_supplier,
)

MARKETPLACE_URL = "https://satu.kz/kz/p97346792-product.html"
OWN_SITE_URL = "https://example-dairy-farm.kz/"


# --- scoring -----------------------------------------------------------------

def test_a_marketplace_card_link_does_not_earn_the_contact_points() -> None:
    no_website = {"supplier_id": "s1", "phone": None, "website": None}
    with_card = {"supplier_id": "s2", "phone": None, "website": MARKETPLACE_URL}

    score_without, factors_without = score_supplier(no_website, [])
    score_with_card, factors_with_card = score_supplier(with_card, [])

    assert score_without == score_with_card
    contacts_without = next(f for f in factors_without if f["key"] == "contacts")
    contacts_with_card = next(f for f in factors_with_card if f["key"] == "contacts")
    assert contacts_without["points"] == 0
    assert contacts_with_card["points"] == 0


def test_a_phone_still_earns_the_contact_points_with_only_a_card_link() -> None:
    supplier = {"supplier_id": "s1", "phone": "+7 777 000 00 00", "website": MARKETPLACE_URL}
    score, factors = score_supplier(supplier, [])
    contacts = next(f for f in factors if f["key"] == "contacts")
    assert contacts["points"] == FACTOR_POINTS["contacts"]


def test_the_supplier_s_own_site_still_earns_the_contact_points() -> None:
    supplier = {"supplier_id": "s1", "phone": None, "website": OWN_SITE_URL}
    score, factors = score_supplier(supplier, [])
    contacts = next(f for f in factors if f["key"] == "contacts")
    assert contacts["points"] == FACTOR_POINTS["contacts"]


# --- website_is_source --------------------------------------------------------

def test_website_is_source_is_true_for_a_marketplace_card() -> None:
    fields = build_product_fields({"supplier_id": "s1", "website": MARKETPLACE_URL})
    assert fields["website_is_source"] is True


def test_website_is_source_is_false_for_the_supplier_s_own_site() -> None:
    fields = build_product_fields({"supplier_id": "s1", "website": OWN_SITE_URL})
    assert fields["website_is_source"] is False


def test_website_is_source_is_false_with_no_website_at_all() -> None:
    fields = build_product_fields({"supplier_id": "s1", "website": None})
    assert fields["website_is_source"] is False


# --- the prompt ---------------------------------------------------------------

def test_the_prompt_does_not_call_a_marketplace_card_a_site() -> None:
    prompt = build_why_contact_prompt(
        [{"supplier_id": "s1", "name": "A", "source": "satu", "website": MARKETPLACE_URL}]
    )
    assert "есть сайт" not in prompt
    assert "карточка в satu" in prompt


def test_the_prompt_still_calls_the_supplier_s_own_site_a_site() -> None:
    prompt = build_why_contact_prompt(
        [{"supplier_id": "s1", "name": "A", "source": "2gis", "website": OWN_SITE_URL}]
    )
    assert "есть сайт" in prompt


def test_the_prompt_tells_the_model_not_to_invent_the_currency() -> None:
    """@security found the model answer 'цена от 12000 KUSD' for a KZT row."""
    prompt = build_why_contact_prompt([{"supplier_id": "s1", "name": "A"}])
    assert "валют" in prompt.lower()
