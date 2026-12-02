# Copyright (c) 2026 Daniil Apukhtin. Provided for evaluation purposes only. All rights reserved. See LICENSE.
"""Regression tests for the limits on /api/enrich and /api/summary.

@security found that the enrichment endpoint did not take an LLM slot at
all: verify_contacts called the provider without one, so a request for 20
suppliers could spend 20 calls, or 40 with the fallback provider. The daily
ceiling of 150 did not apply there.

The same endpoint also kept the old check-then-consume order, so parallel
requests passed the check together.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.llm import LLMProvider  # noqa: E402


class CountingProvider(LLMProvider):
    """Counts the calls and records whether a slot was taken."""

    name = "minimax"

    def __init__(self) -> None:
        super().__init__()
        self.calls = 0
        self.slots_taken = 0

    async def summarize(self, prompt: str, slot=None) -> str:
        if slot is not None:
            if not slot():
                from app.llm_fallback import LLMUnavailable
                self.slots_taken += 1
                raise LLMUnavailable(self.name, "budget exhausted")
            self.slots_taken += 1
        self.calls += 1
        return "[]"


def _app(tmp_path, monkeypatch, llm_per_ip=10, llm_total=100, live_per_ip=100):
    """An app with its own store, budget and search service."""
    from fastapi.testclient import TestClient
    from app.main import app
    from app.budget import BudgetManager
    from app.search import SearchService
    from app.store import SQLiteStore

    monkeypatch.setenv("DB_PATH", str(tmp_path / "enrich.db"))

    def install():
        store = SQLiteStore(str(tmp_path / "enrich.db"))
        budget = BudgetManager(store, daily_total=1000, daily_per_ip=live_per_ip,
                               daily_llm_total=llm_total, daily_llm_per_ip=llm_per_ip)
        app.state.store = store
        app.state.budget = budget
        app.state.service = SearchService(
            store, budget, app.state.registry, cache_ttl=3600
        )
        return store, budget

    return app, TestClient(app), install


def _seed(store, count=3):
    """Suppliers with a website, so the enrichment path is taken."""
    for index in range(count):
        store.upsert_supplier({
            "supplier_id": f"s{index}",
            "name": f"Поставщик {index}",
            "category": "Овощи",
            "city": "Алматы",
            "address": f"Алматы, ул. {index}",
            "latitude": 43.25,
            "longitude": 76.89,
            "website": f"https://example{index}.test/",
            "rating": 4.5,
            "price_from": 1200,
            "price_currency": "KZT",
            "price_approximate": 1,
            "source": "2gis",
            "updated_at": "2026-12-01T00:00:00Z",
        })


@pytest.fixture()
def fake_site(monkeypatch):
    """A supplier site that returns a phone number.

    Without a contact on the page there is nothing to verify and the LLM is
    not called at all - which would make the limit tests meaningless.
    """
    from app import enrichment

    async def fake_fetch(url, timeout=10.0, max_bytes=None):
        return ("Свяжитесь: +7 727 000 00 00", "https://example.test/")

    monkeypatch.setattr(enrichment, "safe_fetch", fake_fetch)


# --- the LLM limit applies to the enrichment --------------------------------
def test_enriching_three_suppliers_calls_the_llm_no_more_than_the_limit(
    tmp_path, monkeypatch, fake_site,
):
    """@security: with LLM_CALLS_DAILY_PER_IP=1, three suppliers mean one call."""
    from app.main import app

    app, client, install = _app(tmp_path, monkeypatch, llm_per_ip=1)
    provider = CountingProvider()
    with client:
        store, budget = install()
        _seed(store, 3)
        app.state.llm = provider
        response = client.post(
            "/api/enrich", json={"supplier_ids": ["s0", "s1", "s2"]},
        )

    assert response.status_code == 200
    assert provider.calls <= 1, (
        f"the LLM was called {provider.calls} times with a per-IP limit of 1"
    )


def test_enriching_takes_an_llm_slot_per_attempt(tmp_path, monkeypatch, fake_site):
    """The slot is taken before the call, not after."""
    from app.main import app

    app, client, install = _app(tmp_path, monkeypatch, llm_per_ip=10)
    provider = CountingProvider()
    with client:
        store, budget = install()
        _seed(store, 3)
        app.state.llm = provider
        client.post("/api/enrich", json={"supplier_ids": ["s0", "s1", "s2"]})

    today = budget._today()
    used = budget.store.counter_get("daily_llm_total", "all", today)
    assert provider.slots_taken == used, (
        "every provider attempt must take a slot from the LLM budget"
    )


def test_the_llm_counter_grows_with_the_enrichment(tmp_path, monkeypatch, fake_site):
    """Without a slot the counter would stay at zero - that was the hole."""
    from app.main import app

    app, client, install = _app(tmp_path, monkeypatch, llm_per_ip=100)
    provider = CountingProvider()
    with client:
        store, budget = install()
        _seed(store, 3)
        app.state.llm = provider
        client.post("/api/enrich", json={"supplier_ids": ["s0", "s1", "s2"]})

    today = budget._today()
    used = budget.store.counter_get("daily_llm_total", "all", today)
    assert used >= 1, "the enrichment must be counted against the LLM budget"


# --- the live-search slot is reserved up front ------------------------------
def test_parallel_enrichments_do_not_exceed_the_live_limit(tmp_path, monkeypatch):
    """The same race as in the search, on the enrichment endpoint."""
    from app.main import app

    app, client, install = _app(tmp_path, monkeypatch, live_per_ip=2, llm_per_ip=100)
    provider = CountingProvider()
    with client:
        store, budget = install()
        _seed(store, 3)
        app.state.llm = provider

        def call(index):
            return client.post(
                "/api/enrich",
                json={"supplier_ids": [f"s{index % 3}"]},
            )

        with concurrent.futures.ThreadPoolExecutor(max_workers=10) as pool:
            futures = [pool.submit(call, i) for i in range(10)]
            results = [f.result() for f in futures]

    ok = sum(1 for r in results if r.status_code == 200)
    refused = sum(1 for r in results if r.status_code == 429)
    assert ok <= 2, f"the per-IP live limit of 2 was bypassed: {ok} accepted"
    assert refused >= 8, "the surplus requests must be refused"


# --- the summary endpoint ---------------------------------------------------
def test_summary_reserves_the_live_slot_before_the_call(tmp_path, monkeypatch):
    """@security: the summary used check -> await -> consume."""
    from app.main import app
    from app.store import SQLiteStore

    app, client, install = _app(tmp_path, monkeypatch, live_per_ip=1)
    provider = CountingProvider()
    with client:
        store, budget = install()
        store.upsert_supplier({
            "supplier_id": "s0",
            "name": "Поставщик",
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
        app.state.llm = provider
        response = client.post("/api/summary", json={"supplier_ids": ["s0"]})

    assert response.status_code == 200
    today = budget._today()
    used = budget.store.counter_get("daily_total", "all", today)
    assert used == 1, "the summary must take a live slot up front"


def test_parallel_summaries_do_not_exceed_the_live_limit(tmp_path, monkeypatch):
    from app.main import app

    app, client, install = _app(tmp_path, monkeypatch, live_per_ip=2)
    provider = CountingProvider()
    with client:
        store, budget = install()
        store.upsert_supplier({
            "supplier_id": "s0",
            "name": "Поставщик",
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
        app.state.llm = provider

        def call():
            return client.post("/api/summary", json={"supplier_ids": ["s0"]})

        with concurrent.futures.ThreadPoolExecutor(max_workers=10) as pool:
            futures = [pool.submit(call) for _ in range(10)]
            results = [f.result() for f in futures]

    ok = sum(1 for r in results if r.status_code == 200)
    refused = sum(1 for r in results if r.status_code == 429)
    assert ok <= 2, f"the per-IP live limit of 2 was bypassed: {ok} accepted"
    assert refused >= 8
