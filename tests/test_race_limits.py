# Copyright (c) 2026 Daniil Apukhtin. Provided for evaluation purposes only. All rights reserved. See LICENSE.
"""Regression tests for the limit race.

@security found that the limits were checked before the upstream call and
consumed after the response. While the network call was in flight, parallel
requests saw an untouched counter and all of them passed the check.

These tests run N requests at once against a deliberately slow adapter and
assert that the number of upstream calls never exceeds the limit.
"""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.adapters.base import AdapterRegistry, SourceAdapter, SupplierRecord  # noqa: E402
from app.budget import BudgetManager  # noqa: E402
from app.llm import LLMProvider  # noqa: E402
from app.llm_fallback import LLMUnavailable  # noqa: E402
from app.search import SearchService  # noqa: E402
from app.store import SQLiteStore  # noqa: E402


class SlowAdapter(SourceAdapter):
    """Adapter with a network-like delay, so the race window is real."""

    name = "2gis"

    def __init__(self, delay: float = 0.3) -> None:
        self.delay = delay
        self.calls = 0

    def search(self, q, city=None, limit=20):
        raise NotImplementedError

    async def asearch(self, q, city=None, limit=20):
        self.calls += 1
        await asyncio.sleep(self.delay)
        return [SupplierRecord(supplier_id=f"x:{q}", name=q)]

    def available(self) -> bool:
        return True


def _service(tmp_path, adapter, total=5, per_ip=2):
    store = SQLiteStore(str(tmp_path / "race.db"))
    budget = BudgetManager(store, daily_total=total, daily_per_ip=per_ip)
    registry = AdapterRegistry()
    registry.register(adapter)
    return SearchService(store, budget, registry, cache_ttl=3600), budget


# --- the race itself -------------------------------------------------------
def test_parallel_searches_do_not_exceed_the_per_ip_limit(tmp_path):
    """The reproduction from @security: 10 parallel requests, limit 2."""
    adapter = SlowAdapter(delay=0.3)
    service, budget = _service(tmp_path, adapter, total=5, per_ip=2)

    results = _run(service, 10)

    live_calls = adapter.calls
    assert live_calls <= 2, f"per-IP limit 2 was bypassed: {live_calls} live calls"
    degraded = sum(r.degraded for r in results)
    assert degraded >= 8, "the surplus requests must degrade, not run live"


def _run(service, count):
    async def go():
        return await asyncio.gather(*[
            service.search(f"молоко {i}", None, "203.0.113.7", source="2gis")
            for i in range(count)
        ])
    return asyncio.run(go())


def test_parallel_searches_do_not_exceed_the_global_limit(tmp_path):
    """Different IPs, so only the global limit can hold them back."""
    adapter = SlowAdapter(delay=0.3)
    service, budget = _service(tmp_path, adapter, total=5, per_ip=100)

    async def go():
        return await asyncio.gather(*[
            service.search(f"молоко {i}", None, f"203.0.113.{i}", source="2gis")
            for i in range(20)
        ])

    results = asyncio.run(go())
    assert adapter.calls <= 5, f"global limit 5 was bypassed: {adapter.calls} live calls"
    assert sum(r.degraded for r in results) >= 15


def test_the_counter_never_goes_above_the_limit(tmp_path):
    """After the burst, the counter must sit at the limit, not above it."""
    adapter = SlowAdapter(delay=0.3)
    service, budget = _service(tmp_path, adapter, total=5, per_ip=2)

    _run(service, 10)

    today = budget._today()
    assert budget.store.counter_get("daily_ip", "203.0.113.7", today) <= 2
    assert budget.store.counter_get("daily_total", "all", today) <= 5


def test_a_failed_upstream_call_still_costs_a_slot(tmp_path):
    """The request was sent, so the quota may already be spent."""
    class BrokenAdapter(SlowAdapter):
        async def asearch(self, q, city=None, limit=20):
            self.calls += 1
            await asyncio.sleep(self.delay)
            raise RuntimeError("upstream down")

    adapter = BrokenAdapter(delay=0.1)
    service, budget = _service(tmp_path, adapter, total=5, per_ip=2)

    asyncio.run(service.search("молоко", None, "203.0.113.7", source="2gis"))

    today = budget._today()
    assert budget.store.counter_get("daily_ip", "203.0.113.7", today) == 1, \
        "a failed upstream call must not give the slot back"


def test_parallel_failures_still_do_not_exceed_the_limit(tmp_path):
    """Even when every call fails, the slots are bounded."""
    class BrokenAdapter(SlowAdapter):
        async def asearch(self, q, city=None, limit=20):
            self.calls += 1
            await asyncio.sleep(self.delay)
            raise RuntimeError("upstream down")

    adapter = BrokenAdapter(delay=0.2)
    service, budget = _service(tmp_path, adapter, total=5, per_ip=2)

    async def go():
        return await asyncio.gather(*[
            service.search(f"молоко {i}", None, "203.0.113.7", source="2gis")
            for i in range(10)
        ])

    asyncio.run(go())
    assert adapter.calls <= 2, f"per-IP limit 2 was bypassed: {adapter.calls}"


# --- the owner bypass stays unlimited --------------------------------------
def test_the_owner_is_not_limited_by_the_race(tmp_path, monkeypatch):
    """The owner bypasses the limit, so the owner may make many calls."""
    monkeypatch.setenv("OWNER_TOKEN", "owner-secret")
    adapter = SlowAdapter(delay=0.1)
    service, budget = _service(tmp_path, adapter, total=2, per_ip=1)

    async def go():
        return await asyncio.gather(*[
            service.search(f"молоко {i}", None, "203.0.113.7",
                           source="2gis", owner_token="owner-secret")
            for i in range(5)
        ])

    results = asyncio.run(go())
    assert adapter.calls == 5, "the owner must not be blocked by the limit"
    assert all(not r.degraded for r in results)


# --- LLM budget ------------------------------------------------------------
class _SlowLLM(LLMProvider):
    name = "minimax"

    def __init__(self, delay: float = 0.3) -> None:
        super().__init__()
        self.delay = delay
        self.calls = 0

    async def summarize(self, prompt: str, slot=None) -> str:
        if slot is not None and not slot():
            raise LLMUnavailable(self.name, "budget exhausted")
        self.calls += 1
        await asyncio.sleep(self.delay)
        self.last_telemetry = {"provider": self.name, "model": "stub"}
        return "сравнение"


def test_parallel_llm_calls_do_not_exceed_the_budget(tmp_path):
    """The same race, on the LLM budget."""
    store = SQLiteStore(str(tmp_path / "llm.db"))
    budget = BudgetManager(store, daily_llm_total=5, daily_llm_per_ip=2)
    provider = _SlowLLM(delay=0.3)

    async def go():
        return await asyncio.gather(*[
            provider.summarize("p", slot=lambda: budget.reserve_llm("203.0.113.7").allowed)
            for _ in range(10)
        ], return_exceptions=True)

    results = asyncio.run(go())
    assert provider.calls <= 2, f"LLM per-IP limit 2 was bypassed: {provider.calls} calls"
    failed = sum(1 for r in results if isinstance(r, LLMUnavailable))
    assert failed >= 8, "the surplus requests must be refused"


def test_each_provider_attempt_costs_a_slot(tmp_path):
    """A fallback chain spends quota on every attempt, not just the first."""
    from app.llm_fallback import FallbackLLMProvider

    store = SQLiteStore(str(tmp_path / "llm2.db"))
    budget = BudgetManager(store, daily_llm_total=10, daily_llm_per_ip=10)

    class Failing(LLMProvider):
        name = "minimax"

        def __init__(self):
            super().__init__()
            self.calls = 0

        async def summarize(self, prompt: str, slot=None) -> str:
            if slot is not None and not slot():
                raise LLMUnavailable(self.name, "budget exhausted")
            self.calls += 1
            raise LLMUnavailable(self.name, "HTTP 429")

    class Working(LLMProvider):
        name = "opencode_go"

        def __init__(self):
            super().__init__()
            self.calls = 0

        async def summarize(self, prompt: str, slot=None) -> str:
            if slot is not None and not slot():
                raise LLMUnavailable(self.name, "budget exhausted")
            self.calls += 1
            return "сравнение"

    failing, working = Failing(), Working()
    chain = FallbackLLMProvider(providers=[failing, working])

    text = asyncio.run(chain.summarize("p", slot=lambda: budget.reserve_llm("203.0.113.7").allowed))

    assert text == "сравнение"
    assert failing.calls == 1
    assert working.calls == 1
    today = budget._today()
    assert budget.store.counter_get("daily_llm_total", "all", today) == 2, \
        "both attempts must be counted"


def test_the_chain_stops_before_spending_when_the_budget_is_gone(tmp_path):
    """No request is sent when there is no slot: nothing is wasted."""
    from app.llm_fallback import FallbackLLMProvider

    store = SQLiteStore(str(tmp_path / "llm3.db"))
    budget = BudgetManager(store, daily_llm_total=0, daily_llm_per_ip=10)

    class Working(LLMProvider):
        name = "opencode_go"

        def __init__(self):
            super().__init__()
            self.calls = 0

        async def summarize(self, prompt: str, slot=None) -> str:
            self.calls += 1
            return "сравнение"

    working = Working()
    chain = FallbackLLMProvider(providers=[working])

    with pytest.raises(LLMUnavailable) as excinfo:
        asyncio.run(chain.summarize("p", slot=lambda: budget.reserve_llm("203.0.113.7").allowed))

    assert working.calls == 0, "the provider must not be called without a slot"
    assert excinfo.value.reason == "budget exhausted"


# --- the atomic reservation primitive -------------------------------------
def test_counter_reserve_refuses_when_the_limit_is_reached(tmp_path):
    store = SQLiteStore(str(tmp_path / "res.db"))
    today = "2026-12-01"
    limits = [("scope", "value", 2)]

    assert store.counter_reserve(today, limits) is True
    assert store.counter_reserve(today, limits) is True
    assert store.counter_reserve(today, limits) is False
    assert store.counter_get("scope", "value", today) == 2


def test_counter_reserve_rolls_back_all_counters(tmp_path):
    """If one counter refuses, no counter is touched."""
    store = SQLiteStore(str(tmp_path / "res2.db"))
    today = "2026-12-01"

    limits = [("total", "all", 5), ("ip", "1.2.3.4", 2)]
    assert store.counter_reserve(today, limits) is True
    assert store.counter_reserve(today, limits) is True

    # The third attempt exceeds the per-IP limit: the total counter must not
    # keep the increment.
    assert store.counter_reserve(today, limits) is False
    assert store.counter_get("total", "all", today) == 2
    assert store.counter_get("ip", "1.2.3.4", today) == 2


def test_counter_reserve_is_atomic_under_concurrency(tmp_path):
    """Many parallel reservations, one slot."""
    store = SQLiteStore(str(tmp_path / "res3.db"))
    today = "2026-12-01"
    limits = [("scope", "value", 5)]

    async def go():
        return await asyncio.gather(*[
            asyncio.to_thread(store.counter_reserve, today, limits)
            for _ in range(50)
        ])

    granted = asyncio.run(go())
    assert sum(1 for g in granted if g) == 5
    assert store.counter_get("scope", "value", today) == 5
