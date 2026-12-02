# Copyright (c) 2026 Daniil Apukhtin. Provided for evaluation purposes only. All rights reserved. See LICENSE.
"""Endpoint-level limit tests through the trusted proxy.

@qa asked for parallel requests from one IP and from different X-Forwarded-For
values through the trusted proxy. The number of live calls must never exceed
the limit.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.adapters.base import AdapterRegistry, SourceAdapter, SupplierRecord  # noqa: E402
from app.budget import BudgetManager  # noqa: E402
from app.store import SQLiteStore  # noqa: E402


class CountingAdapter(SourceAdapter):
    """Adapter that counts calls and takes its time."""

    name = "2gis"

    def __init__(self, delay: float = 0.05) -> None:
        self.delay = delay
        self.calls = 0

    def search(self, query, city=None, limit=20):
        raise NotImplementedError

    async def asearch(self, query, city=None, limit=20):
        self.calls += 1
        await asyncio.sleep(self.delay)
        return [SupplierRecord(supplier_id=f"x:{query}", name=query)]

    def available(self) -> bool:
        return True


def _app_with(tmp_path, monkeypatch, adapter, total, per_ip):
    """An app with its own store, budget, registry and search service.

    The pieces are returned as a callable because the app's lifespan rebuilds
    the store, the budget and the service on startup. Anything set before that
    is overwritten, so it has to be applied after the client context is open.
    """
    from fastapi.testclient import TestClient
    from app.main import app
    from app.search import SearchService

    monkeypatch.setenv("DB_PATH", str(tmp_path / "proxy.db"))

    def install():
        store = SQLiteStore(str(tmp_path / "proxy.db"))
        budget = BudgetManager(store, daily_total=total, daily_per_ip=per_ip)
        registry = AdapterRegistry()
        registry.register(adapter)
        app.state.store = store
        app.state.budget = budget
        app.state.registry = registry
        # The search service holds its own registry reference, so it must be
        # rebuilt - otherwise the counting adapter is never called.
        app.state.service = SearchService(store, budget, registry, cache_ttl=3600)
        return store, budget

    return app, TestClient(app), install


def _search(client, query, xff):
    """The search endpoint takes `q` as a query parameter."""
    return client.post(
        f"/api/search?q={query}",
        headers={"X-Forwarded-For": xff},
    )


def _parallel(client, count, xff_for):
    """Fire `count` requests at once, from real threads.

    Threads, not asyncio: the TestClient runs the app on its own loop, so the
    requests must come from outside it for the race to be real.
    """
    with concurrent.futures.ThreadPoolExecutor(max_workers=count) as pool:
        futures = [
            pool.submit(_search, client, f"молоко {i}", xff_for(i))
            for i in range(count)
        ]
        return [f.result() for f in futures]


def _parallel_summary(client, count):
    """Fire `count` summary requests at once, from real threads."""
    def call():
        return client.post("/api/summary", json={"supplier_ids": ["test:1"]})

    with concurrent.futures.ThreadPoolExecutor(max_workers=count) as pool:
        futures = [pool.submit(call) for _ in range(count)]
        return [f.result() for f in futures]


def test_parallel_requests_with_different_xff_respect_the_global_limit(
    tmp_path, monkeypatch,
):
    """Different client IPs, so only the global limit can hold them back."""
    monkeypatch.setenv("TRUSTED_PROXIES", "testclient")
    adapter = CountingAdapter()
    app, client, install = _app_with(tmp_path, monkeypatch, adapter, total=3, per_ip=100)

    with client:
        install()
        results = _parallel(client, 15, lambda i: f"203.0.113.{i}")

    # A non-degraded response may still be a cache hit: cached requests are
    # free and unlimited by design. What matters is the number of calls that
    # actually reached the upstream adapter.
    from_cache = sum(1 for r in results
                      if r.status_code == 200 and r.json().get("from_cache"))
    degraded = sum(1 for r in results if r.status_code == 200 and r.json().get("degraded"))
    assert adapter.calls <= 3, f"global limit 3 was bypassed: {adapter.calls} live calls"
    assert degraded >= 12, "the surplus requests must degrade"


def test_parallel_requests_with_the_same_xff_respect_the_per_ip_limit(
    tmp_path, monkeypatch,
):
    """One client, many parallel requests."""
    monkeypatch.setenv("TRUSTED_PROXIES", "testclient")
    adapter = CountingAdapter()
    app, client, install = _app_with(tmp_path, monkeypatch, adapter, total=100, per_ip=2)

    with client:
        install()
        _parallel(client, 15, lambda i: "203.0.113.7")

    assert adapter.calls <= 2, f"per-IP limit 2 was bypassed: {adapter.calls} live calls"


def test_a_spoofed_xff_from_an_untrusted_peer_does_not_escape_the_limit(
    tmp_path, monkeypatch,
):
    """Without a trusted proxy the XFF is ignored, so the limit still holds."""
    monkeypatch.setenv("TRUSTED_PROXIES", "10.99.0.1")
    adapter = CountingAdapter()
    app, client, install = _app_with(tmp_path, monkeypatch, adapter, total=100, per_ip=2)

    with client:
        install()
        _parallel(client, 10, lambda i: f"198.51.100.{i}")

    assert adapter.calls <= 2, f"per-IP limit 2 was bypassed: {adapter.calls} live calls"


def test_the_llm_budget_holds_under_parallel_summary_requests(tmp_path, monkeypatch):
    """The same race, on /api/summary."""
    from fastapi.testclient import TestClient
    from app.main import app
    from app.llm import LLMProvider
    from app.llm_fallback import LLMUnavailable

    class SlowLLM(LLMProvider):
        name = "minimax"

        def __init__(self):
            super().__init__()
            self.calls = 0

        async def summarize(self, prompt: str, slot=None) -> str:
            if slot is not None and not slot():
                raise LLMUnavailable(self.name, "budget exhausted")
            self.calls += 1
            await asyncio.sleep(0.05)
            self.last_telemetry = {"provider": self.name, "model": "stub"}
            return "сравнение"

    monkeypatch.setenv("DB_PATH", str(tmp_path / "summary-race.db"))
    store = SQLiteStore(str(tmp_path / "summary-race.db"))
    budget = BudgetManager(store, daily_total=100, daily_per_ip=100,
                           daily_llm_total=3, daily_llm_per_ip=3)
    app.state.store = store
    app.state.budget = budget
    app.state.llm = SlowLLM()

    store.upsert_supplier({
        "supplier_id": "test:1",
        "name": "Тестовый поставщик",
        "category": "Продукты питания",
        "city": "Алматы",
        "address": "Алматы, ул. Тестовая, 1",
        "latitude": 43.2514,
        "longitude": 76.8897,
        "rating": 4.4,
        "price_from": 1250,
        "price_currency": "KZT",
        "price_approximate": 1,
        "source": "test",
        "updated_at": "2026-12-01T00:00:00Z",
    })

    provider = app.state.llm
    client = TestClient(app)
    with client:
        results = _parallel_summary(client, 12)

    assert provider.calls <= 3, f"LLM budget was bypassed: {provider.calls} calls"
    ok = sum(1 for r in results if r.status_code == 200)
    assert ok <= 3, f"too many successful summaries: {ok}"
    refused = sum(1 for r in results if r.status_code == 429)
    assert refused >= 9, "the surplus requests must be refused with 429"
