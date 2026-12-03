# Copyright (c) 2026 Daniil Apukhtin. Provided for evaluation purposes only. All rights reserved. See LICENSE.
"""The fixes the live run on the stand asked for.

Four things came out of the live run:

* the telephone of the marketplace itself must not be passed off as the
  telephone of a supplier;
* an answer of the model that is not JSON deserves one more question, and
  a refusal does not;
* the list of a source that was cut at the limit must not be shown as the
  whole of it;
* the demo queries of the README must work offline as well.
"""
from __future__ import annotations

import asyncio
import json
from typing import Any

import pytest

from app.enrichment import _is_marketplace_phone, extract_contacts
from app.search import SearchOutcome
from app.why_contact import build_why_contact


# --- the telephone of the marketplace --------------------------------------

@pytest.mark.parametrize("value", [
    "+7 (717) 297 2000",
    "+7 717 297 2000",
    "8 717 297 2000",
    "+7 (747) 2000 500",
    "7172972000",
])
def test_the_telephone_of_the_marketplace_is_not_a_contact(value: str) -> None:
    """The support number of satu.kz is the platform's, not a supplier's."""
    assert _is_marketplace_phone(value) is True


@pytest.mark.parametrize("value", [
    "+7 (777) 385-25-78",
    "+7 (777) 236-28-27",
    "+7 (701) 123-45-67",
])
def test_the_telephone_of_a_supplier_is_a_contact(value: str) -> None:
    assert _is_marketplace_phone(value) is False


def test_the_platform_number_is_dropped_from_the_page() -> None:
    """The number of the platform is not in the contacts of a supplier."""
    html = """
    <html><body>
      <script type="application/ld+json">
      {"@type": "Organization", "telephone": "+7 (717) 297 2000",
       "name": "Компания", "url": "https://satu.kz/kz/c1-firma.html"}
      </script>
      <p>Телефон: +7 (717) 297 2000</p>
      <p>Телефон: +7 (777) 385-25-78</p>
    </body></html>
    """
    contacts = extract_contacts(html, "https://satu.kz/kz/c1-firma.html")
    phones = [c.value for c in contacts if c.kind == "phone"]
    assert "+7 (717) 297 2000" not in phones
    assert "+7 (777) 385-25-78" in phones


# --- one more question when the answer is not JSON --------------------------

class _AnsweringProvider:
    """A provider that answers with a fixed list of answers."""

    def __init__(self, answers: list[str]) -> None:
        self.answers = answers
        self.calls = 0
        self.prompts: list[str] = []

    async def summarize(self, prompt: str, slot: Any = None) -> str:
        self.prompts.append(prompt)
        answer = self.answers[min(self.calls, len(self.answers) - 1)]
        self.calls += 1
        return answer


def _supplier(sid: str = "satu:1") -> dict[str, Any]:
    return {
        "supplier_id": sid,
        "name": "Поставщик",
        "city": "Алматы",
        "category": "Бакалея",
        "price_from": 100.0,
        "website": "https://satu.kz/kz/c1-firma.html",
    }


def test_an_answer_that_is_not_json_gets_one_more_question() -> None:
    """The reasoning models wrap the array in prose. One more question."""
    provider = _AnsweringProvider([
        "Вот ответ: [{'supplier_id': 'satu:1', 'why_contact': 'Рядом'}]",
        '[{"supplier_id": "satu:1", "why_contact": "Поставщик рядом"}]',
    ])
    lines = asyncio.run(build_why_contact([_supplier()], provider))
    assert provider.calls == 2
    assert lines.get("satu:1") == "Поставщик рядом"


def test_a_refusal_is_not_asked_again() -> None:
    """A model that refused did not make a mistake in the format."""
    provider = _AnsweringProvider(["Я не могу выполнить этот запрос"])
    lines = asyncio.run(build_why_contact([_supplier()], provider))
    assert provider.calls == 1
    assert lines == {}


def test_a_good_answer_is_not_asked_again() -> None:
    provider = _AnsweringProvider([
        '[{"supplier_id": "satu:1", "why_contact": "Рядом"}]',
    ])
    lines = asyncio.run(build_why_contact([_supplier()], provider))
    assert provider.calls == 1
    assert lines.get("satu:1") == "Рядом"


def test_the_retry_asks_for_the_format_again() -> None:
    provider = _AnsweringProvider([
        "не JSON",
        '[{"supplier_id": "satu:1", "why_contact": "Рядом"}]',
    ])
    asyncio.run(build_why_contact([_supplier()], provider))
    assert len(provider.prompts) == 2
    assert "JSON" in provider.prompts[1]


# --- a list cut at the limit ------------------------------------------------

def test_a_list_at_the_limit_is_marked_as_cut() -> None:
    """A list that stands at the limit was cut there."""
    outcome = SearchOutcome(suppliers=[], truncated=True)
    assert outcome.to_payload()["truncated"] is True


def test_a_short_list_is_not_marked_as_cut() -> None:
    outcome = SearchOutcome(suppliers=[], truncated=False)
    assert outcome.to_payload()["truncated"] is False


class _Record:
    """A supplier record with only a row."""

    def __init__(self, index: int) -> None:
        self.index = index

    def to_row(self) -> dict[str, Any]:
        return {"supplier_id": str(self.index)}


class _CountingAdapter:
    """A source that always answers with as many records as asked for."""

    def __init__(self, count: int) -> None:
        self.count = count

    def available(self) -> bool:
        return True

    def identity(self) -> str:
        return "counting"

    def search(self, query: str, city: Any = None, limit: int = 20) -> list[_Record]:
        return [_Record(i) for i in range(self.count)]


class _Store:
    def cache_get(self, key: str) -> Any:
        return None

    def cache_put(self, *args: Any, **kwargs: Any) -> None:
        pass

    def record_run(self, *args: Any, **kwargs: Any) -> None:
        pass

    def upsert_suppliers(self, *args: Any, **kwargs: Any) -> None:
        pass


class _Budget:
    def reserve(self, ip: str, token: Any = None) -> Any:
        class _Decision:
            allowed = True
            reason = ""
            bypassed = False
            total_limit = 5
            ip_limit = 2
            total_used = 0
            ip_used = 0

        return _Decision()


class _Registry:
    def __init__(self, adapter: Any) -> None:
        self.adapter = adapter

    def register(self, adapter: Any) -> None:
        pass

    def get_by_identity(self, name: str) -> Any:
        return self.adapter if self.adapter.identity() == name else None

    def get(self, name: str) -> Any:
        return self.adapter


def _search_service(count: int) -> Any:
    from app.search import SearchService

    return SearchService(_Store(), _Budget(), _Registry(_CountingAdapter(count)),
                         default_source="counting")


def test_a_list_that_stands_at_the_limit_is_marked_as_cut() -> None:
    """A list of exactly the limit was cut there: there may be more."""
    service = _search_service(50)
    outcome = asyncio.run(service.search("x", None, "1.1.1.1", limit=50))
    assert len(outcome.suppliers) == 50
    assert outcome.truncated is True


def test_a_list_below_the_limit_is_not_marked_as_cut() -> None:
    service = _search_service(10)
    outcome = asyncio.run(service.search("x", None, "1.1.1.1", limit=50))
    assert len(outcome.suppliers) == 10
    assert outcome.truncated is False


# --- the demo queries work offline ------------------------------------------

def test_the_packaging_query_works_in_the_fixtures() -> None:
    """@qa: the demo queries of the README must work offline as well."""
    from app.adapters.satu import SatuAdapter

    adapter = SatuAdapter()
    records = adapter.search("упаковка", "Алматы", limit=50)
    assert records, "the packaging category must be in the fixtures"
    assert all(r.price_from for r in records), "every entry must have a price"


def test_every_category_of_the_demo_is_in_the_fixtures() -> None:
    from app.adapters.satu import SatuAdapter

    adapter = SatuAdapter()
    for category in ("напитки", "овощи и фрукты", "бакалея",
                     "молочные продукты", "хлебобулочные", "упаковка"):
        records = adapter.search(category, "Алматы", limit=50)
        assert records, category
