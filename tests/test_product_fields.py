# Copyright (c) 2026 Daniil Apukhtin. Provided for evaluation purposes only. All rights reserved. See LICENSE.
"""Tests for the product fields: scoring, fact extraction and the contract."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.facts import (  # noqa: E402
    extract_certificates,
    extract_delivery,
    extract_facts,
    extract_min_quantity,
    extract_service_region,
)
from app.fields import MAX_SCORE, build_score, clamp_why_contact  # noqa: E402
from app.scoring import build_product_fields, build_why_contact_prompt, score_supplier  # noqa: E402
from app.why_contact import parse_why_contact  # noqa: E402


URL = "https://example.com/about"


# --- the contract shape ----------------------------------------------------
def test_the_product_fields_have_the_agreed_shape():
    fields = build_product_fields(
        {"supplier_id": "s1", "name": "Ферма", "price_from": 1200, "phone": "+7 727 000 00 00"},
        [
            {"kind": "certificate", "value": "ISO 22000", "source_url": URL},
            {"kind": "delivery", "value": "Доставка по городу от 50 000 ₸", "source_url": URL},
            {"kind": "service_region", "value": "Алматы и область", "source_url": URL},
        ],
        why_contact="Есть цена и сертификаты.",
    )
    assert set(fields) == {
        "score", "score_factors", "why_contact", "certificates", "delivery",
        "service_region", "website_is_source",
    }
    assert isinstance(fields["score"], int)
    assert isinstance(fields["score_factors"], list)
    assert isinstance(fields["certificates"], list)


def test_score_is_an_integer_between_zero_and_hundred():
    fields = build_product_fields({"supplier_id": "s1", "name": "Ферма"})
    assert isinstance(fields["score"], int)
    assert 0 <= fields["score"] <= MAX_SCORE


def test_score_is_the_sum_of_the_factor_points():
    fields = build_product_fields(
        {"supplier_id": "s1", "name": "Ферма", "price_from": 100, "phone": "+7 727 000 00 00"},
        [{"kind": "certificate", "value": "HACCP", "source_url": URL}],
    )
    assert fields["score"] == sum(f["points"] for f in fields["score_factors"])


def test_every_factor_is_always_present():
    """A factor with no data stays in the list with zero points."""
    fields = build_product_fields({"supplier_id": "s1", "name": "Ферма"})
    keys = [f["key"] for f in fields["score_factors"]]
    assert keys == [
        "contacts", "price", "min_quantity", "delivery", "region",
    ]


def test_the_certificates_are_not_a_factor():
    """No source publishes them, so a factor would only cost everybody
    the same fifteen points and make the top score look like a bug."""
    fields = build_product_fields({"supplier_id": "s1", "name": "Ферма"})
    keys = [f["key"] for f in fields["score_factors"]]
    assert "certificates" not in keys
    # The field itself stays: the card says "не указано".
    assert fields["certificates"] == []


def test_the_maximum_score_is_still_hundred():
    from app.fields import MAX_SCORE, SCORE_FACTORS

    assert MAX_SCORE == 100
    assert sum(f["max"] for f in SCORE_FACTORS) == 100


def test_the_score_never_exceeds_hundred_even_with_broken_input():
    total, factors = build_score({f["key"]: 9999 for f in
                                  __import__("app.fields", fromlist=["SCORE_FACTORS"]).SCORE_FACTORS})
    assert total == MAX_SCORE
    assert all(f["points"] <= f["max"] for f in factors)


def test_a_missing_field_costs_points():
    """No contact and no price means fewer points than having both."""
    bare, _ = score_supplier({"supplier_id": "s1", "name": "Ферма"})
    full, _ = score_supplier(
        {"supplier_id": "s1", "name": "Ферма", "price_from": 100, "phone": "+7 727 000"}
    )
    assert full > bare


def test_the_score_does_not_depend_on_the_llm():
    """The score is computed from the data, so the same data gives the same score."""
    supplier = {"supplier_id": "s1", "name": "Ферма", "price_from": 100}
    first, _ = score_supplier(supplier)
    second, _ = score_supplier(supplier)
    assert first == second


def test_certificates_are_objects_with_a_name_and_a_source():
    fields = build_product_fields(
        {"supplier_id": "s1", "name": "Ферма"},
        [{"kind": "certificate", "value": "ISO 22000", "source_url": URL}],
    )
    assert fields["certificates"] == [{"name": "ISO 22000", "source_url": URL}]


def test_delivery_and_region_are_objects_with_text_and_source():
    fields = build_product_fields(
        {"supplier_id": "s1", "name": "Ферма"},
        [
            {"kind": "delivery", "value": "Доставка по городу", "source_url": URL},
            {"kind": "service_region", "value": "Алматы", "source_url": URL},
        ],
    )
    assert fields["delivery"] == {"text": "Доставка по городу", "source_url": URL}
    assert fields["service_region"] == {"text": "Алматы", "source_url": URL}


def test_a_value_without_a_source_is_not_shown():
    """@product: a value that cannot be confirmed by a source is not shown."""
    fields = build_product_fields(
        {"supplier_id": "s1", "name": "Ферма"},
        [
            {"kind": "delivery", "value": "Доставка по городу", "source_url": ""},
            {"kind": "service_region", "value": "Алматы", "source_url": ""},
            {"kind": "certificate", "value": "ISO 22000", "source_url": ""},
        ],
    )
    assert fields["delivery"] is None
    assert fields["service_region"] is None
    assert fields["certificates"] == []


def test_why_contact_is_null_when_nothing_was_written():
    fields = build_product_fields({"supplier_id": "s1", "name": "Ферма"})
    assert fields["why_contact"] is None


def test_why_contact_is_cut_to_the_agreed_length():
    long_text = "Причина " * 100
    cleaned = clamp_why_contact(long_text)
    assert len(cleaned) <= 201
    assert cleaned.endswith("…")


# --- fact extraction -------------------------------------------------------
def test_a_certificate_is_read_when_the_page_states_it():
    text = "Наша компания имеет сертификат ISO 22000 и работает с 2010 года."
    facts = extract_certificates(text, URL)
    assert [f.value for f in facts] == ["ISO 22000"]
    assert facts[0].source_url == URL


def test_a_standard_without_certification_context_is_not_a_certificate():
    """The standard is mentioned, but the page does not claim it."""
    text = "Мы привезли документацию по ISO 22000 в архиве, заявки принимаем."
    facts = extract_certificates(text, URL)
    assert facts == []


def test_delivery_terms_are_read_from_the_page():
    text = "Доставка по городу от 50 000 ₸, бесплатно при заказе от 200 000 ₸."
    facts = extract_delivery(text, URL)
    assert facts
    assert "оставк" in facts[0].value


def test_the_service_region_is_read_from_the_page():
    text = "Мы работаем по Алматы и Астане."
    facts = extract_service_region(text, URL)
    assert facts
    assert "Алмат" in facts[0].value


def test_the_minimum_order_is_read_from_the_page():
    text = "Минимальный заказ 500 кг, для мелкого опта условия обсуждаются."
    facts = extract_min_quantity(text, URL)
    assert facts
    assert "инимальн" in facts[0].value


def test_a_page_with_nothing_states_nothing():
    facts = extract_facts("Просто текст про компанию без фактов.", URL)
    assert facts == []


def test_every_fact_carries_its_source():
    text = "Сертификат ISO 9001. Работаем по Алматы. Доставка по городу бесплатно."
    for fact in extract_facts(text, URL):
        assert fact.source_url == URL


# --- the why_contact prompt ------------------------------------------------
def test_the_prompt_only_lists_the_fields_that_arrived():
    prompt = build_why_contact_prompt([
        {"supplier_id": "s1", "name": "Ферма", "price_from": 1200,
         "price_currency": "KZT", "rating": 4.5},
    ])
    assert "цена от 1200 KZT" in prompt
    assert "рейтинг 4.5" in prompt
    # No certificate was supplied, so none may appear in the prompt.
    assert "сертификаты" not in prompt
    assert "доставка" not in prompt


def test_the_prompt_says_the_data_is_untrusted():
    prompt = build_why_contact_prompt([{"supplier_id": "s1", "name": "Ферма"}])
    assert "недоверенные" in prompt
    assert "игнорируй" in prompt


def test_the_prompt_mentions_the_length_limit():
    prompt = build_why_contact_prompt([{"supplier_id": "s1", "name": "Ферма"}])
    assert "200 символов" in prompt


# --- parsing the answer ----------------------------------------------------
def test_the_answer_is_parsed_by_supplier_id():
    raw = '[{"supplier_id": "s1", "why_contact": "Есть цена."}]'
    out = parse_why_contact(raw, [{"supplier_id": "s1"}])
    assert out == {"s1": "Есть цена."}


def test_an_answer_with_an_unknown_supplier_is_dropped():
    raw = '[{"supplier_id": "made-up", "why_contact": "Причина."}]'
    assert parse_why_contact(raw, [{"supplier_id": "s1"}]) == {}


def test_an_answer_that_is_not_json_yields_nothing():
    assert parse_why_contact("не json вовсе", [{"supplier_id": "s1"}]) == {}
    assert parse_why_contact("", [{"supplier_id": "s1"}]) == {}
    assert parse_why_contact(None, [{"supplier_id": "s1"}]) == {}


def test_an_answer_with_a_non_string_line_is_dropped():
    raw = '[{"supplier_id": "s1", "why_contact": 42}]'
    assert parse_why_contact(raw, [{"supplier_id": "s1"}]) == {}
