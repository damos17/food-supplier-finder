# Copyright (c) 2026 Daniil Apukhtin. Provided for evaluation purposes only. All rights reserved. See LICENSE.
"""Endpoint tests for the product fields."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.llm import LLMProvider  # noqa: E402


class StubProvider(LLMProvider):
    """A provider that answers with a fixed JSON array."""

    name = "minimax"

    def __init__(self, answer: str = "[]") -> None:
        super().__init__()
        self.answer = answer
        self.calls = 0
        self.prompts: list[str] = []

    async def summarize(self, prompt: str, slot=None) -> str:
        if slot is not None and not slot():
            from app.llm_fallback import LLMUnavailable
            raise LLMUnavailable(self.name, "budget exhausted")
        self.calls += 1
        self.prompts.append(prompt)
        if self.answer == "ECHO_FIRST_ID":
            # Answer for the first id in the prompt, the way a model would.
            import re
            match = re.search(r"supplier_id=([^\s|]+)", prompt)
            supplier_id = match.group(1) if match else ""
            return json.dumps(
                [{"supplier_id": supplier_id, "why_contact": "Есть цена и телефон."}],
                ensure_ascii=False,
            )
        return self.answer


def _app(tmp_path, monkeypatch):
    """An app with its own store and budget.

    The state is installed through the returned callable because the app's
    lifespan rebuilds the store and the budget on startup: anything set
    before the client context is open would be overwritten.

    The search service keeps its own reference to the budget, so it is
    rebuilt too - otherwise a changed limit would not take effect.
    """
    from fastapi.testclient import TestClient
    from app.main import app
    from app.budget import BudgetManager
    from app.search import SearchService
    from app.store import SQLiteStore

    monkeypatch.setenv("DB_PATH", str(tmp_path / "fields.db"))

    def install():
        store = SQLiteStore(str(tmp_path / "fields.db"))
        budget = BudgetManager(store, daily_total=1000, daily_per_ip=1000,
                               daily_llm_total=1000, daily_llm_per_ip=1000)
        app.state.store = store
        app.state.budget = budget
        app.state.service = SearchService(
            store, budget, app.state.registry, cache_ttl=3600
        )
        return store, budget

    return app, TestClient(app), install


# --- the fields are in the answer ------------------------------------------
def test_the_search_answer_carries_the_product_fields(tmp_path, monkeypatch):
    from app.main import app

    app, client, install = _app(tmp_path, monkeypatch)
    with client:
        install()
        response = client.post("/api/search?q=овощи&city=Алматы")

    assert response.status_code == 200
    suppliers = response.json()["suppliers"]
    assert suppliers
    for supplier in suppliers:
        assert "score" in supplier
        assert "score_factors" in supplier
        assert "why_contact" in supplier
        assert "certificates" in supplier
        assert "delivery" in supplier
        assert "service_region" in supplier


def test_the_supplier_list_carries_the_product_fields(tmp_path, monkeypatch):
    from app.main import app

    app, client, install = _app(tmp_path, monkeypatch)
    with client:
        install()
        client.post("/api/search?q=овощи&city=Алматы")
        response = client.get("/api/suppliers")

    assert response.status_code == 200
    for supplier in response.json()["suppliers"]:
        assert isinstance(supplier["score"], int)
        assert isinstance(supplier["certificates"], list)


def test_the_supplier_detail_carries_the_product_fields(tmp_path, monkeypatch):
    from app.main import app

    app, client, install = _app(tmp_path, monkeypatch)
    with client:
        install()
        search = client.post("/api/search?q=овощи&city=Алматы")
        supplier_id = search.json()["suppliers"][0]["supplier_id"]
        response = client.get(f"/api/suppliers/{supplier_id}")

    assert response.status_code == 200
    supplier = response.json()["supplier"]
    assert "score" in supplier
    assert "score_factors" in supplier


# --- why_contact ------------------------------------------------------------
def test_why_contact_is_filled_in_from_the_llm(tmp_path, monkeypatch):
    from app.main import app

    app, client, install = _app(tmp_path, monkeypatch)
    provider = StubProvider("ECHO_FIRST_ID")
    with client:
        install()
        app.state.llm = provider
        response = client.post("/api/search?q=овощи&city=Алматы")

    assert response.status_code == 200
    suppliers = response.json()["suppliers"]
    assert provider.calls == 1
    assert any(s.get("why_contact") == "Есть цена и телефон." for s in suppliers)


def test_why_contact_is_null_when_the_llm_cannot_answer(tmp_path, monkeypatch):
    """A broken answer leaves the field null and the search intact."""
    from app.main import app

    app, client, install = _app(tmp_path, monkeypatch)
    provider = StubProvider("просто текст без JSON")
    with client:
        install()
        app.state.llm = provider
        response = client.post("/api/search?q=овощи&city=Алматы")

    assert response.status_code == 200
    for supplier in response.json()["suppliers"]:
        assert supplier["why_contact"] is None


def test_why_contact_does_not_break_the_search_when_the_llm_fails(tmp_path, monkeypatch):
    from app.main import app
    from app.llm_fallback import LLMUnavailable

    class Broken(LLMProvider):
        name = "minimax"

        async def summarize(self, prompt: str, slot=None) -> str:
            raise LLMUnavailable(self.name, "HTTP 500")

    app, client, install = _app(tmp_path, monkeypatch)
    with client:
        install()
        app.state.llm = Broken()
        response = client.post("/api/search?q=овощи&city=Алматы")

    assert response.status_code == 200
    assert response.json()["suppliers"]
    for supplier in response.json()["suppliers"]:
        assert supplier["why_contact"] is None
        assert isinstance(supplier["score"], int)


def test_why_contact_is_not_asked_in_the_degraded_mode(tmp_path, monkeypatch):
    """A degraded answer has no live data, so the LLM is not called for it."""
    from app.main import app

    app, client, install = _app(tmp_path, monkeypatch)
    provider = StubProvider("[]")
    with client:
        store, budget = install()
        app.state.llm = provider
        # Exhaust the live-search budget so the search degrades. The query
        # is new, so it is not served from the cache.
        budget.daily_total = 0
        budget.daily_per_ip = 0
        response = client.post("/api/search?q=свежий%20запрос&city=Алматы")

    assert response.status_code == 200
    assert response.json()["degraded"] is True
    assert provider.calls == 0


def test_the_mock_provider_is_not_asked_for_why_contact(tmp_path, monkeypatch):
    """The mock returns prose; asking it would waste a budget slot."""
    from app.llm import MockLLMProvider
    from app.main import app

    app, client, install = _app(tmp_path, monkeypatch)
    provider = MockLLMProvider()
    with client:
        install()
        app.state.llm = provider
        response = client.post("/api/search?q=овощи&city=Алматы")

    assert response.status_code == 200
    for supplier in response.json()["suppliers"]:
        assert supplier["why_contact"] is None


def test_the_llm_budget_is_respected_for_why_contact(tmp_path, monkeypatch):
    """No slot, no question."""
    from app.main import app

    app, client, install = _app(tmp_path, monkeypatch)
    provider = StubProvider('[]')
    with client:
        store, budget = install()
        app.state.llm = provider
        budget.daily_llm_total = 0
        response = client.post("/api/search?q=овощи&city=Алматы")

    assert response.status_code == 200
    assert provider.calls == 0
    for supplier in response.json()["suppliers"]:
        assert supplier["why_contact"] is None


# --- the facts are stored with their source --------------------------------
def test_the_facts_are_stored_with_their_source(tmp_path, monkeypatch):
    from app.main import app
    from app.store import SQLiteStore

    app, client, install = _app(tmp_path, monkeypatch)
    with client:
        store, _budget = install()
        store.upsert_supplier({
            "supplier_id": "s1",
            "name": "Ферма",
            "category": "Овощи",
            "city": "Алматы",
            "address": "Алматы",
            "latitude": 43.25,
            "longitude": 76.89,
            "rating": 4.5,
            "price_from": 1200,
            "price_currency": "KZT",
            "price_approximate": 1,
            "source": "2gis",
            "updated_at": "2026-12-01T00:00:00Z",
        })
        store.upsert_fact({
            "fact_id": "s1:certificate:ISO 22000",
            "supplier_id": "s1",
            "kind": "certificate",
            "value": "ISO 22000",
            "source_url": "https://example.com/about",
        })
        response = client.get("/api/suppliers")

    suppliers = {s["supplier_id"]: s for s in response.json()["suppliers"]}
    certs = suppliers["s1"]["certificates"]
    assert certs == [{"name": "ISO 22000", "source_url": "https://example.com/about"}]
