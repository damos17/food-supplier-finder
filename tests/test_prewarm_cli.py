# Copyright (c) 2026 Daniil Apukhtin. Provided for evaluation purposes only. All rights reserved. See LICENSE.
"""The prewarm command: what must never happen to a pinned demo.

@product's seven requirements, each with its own test:

  1. No OWNER_TOKEN -> refuse before the first request.
  2. A degraded or empty query is not pinned; an old pinned entry for
     the same key survives untouched.
  3. The final table reports every query, and the command exits
     non-zero if not all of them ended up pinned.
  4. `cache_put` never un-pins an already-pinned row on a plain re-fetch
     (`MAX(is_pinned)`).
  5. `--no-pin` collects and prints but pins nothing.
  6. `--pin-only` pins straight from the cache, no network, no model -
     and only when BOTH halves of the answer (suppliers and the ":why"
     lines) are already there and non-empty. This is the test
     @security asked for by name.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.llm import LLMProvider  # noqa: E402
from app.prewarm import DemoQuery, _select_queries, demo_query_strings, main  # noqa: E402
from app.prewarm_runner import pin_only, resolved_cache_key, warm_up  # noqa: E402


class EchoProvider(LLMProvider):
    """Answers one "why contact" line per supplier id in the prompt."""

    name = "minimax"

    def __init__(self) -> None:
        super().__init__()
        self.calls = 0

    async def summarize(self, prompt: str, slot=None) -> str:
        if slot is not None and not slot():
            from app.llm_fallback import LLMUnavailable
            raise LLMUnavailable(self.name, "budget exhausted")
        self.calls += 1
        import re
        ids = re.findall(r"supplier_id=([^\s|]+)", prompt)
        return json.dumps(
            [{"supplier_id": i, "why_contact": f"Стоит связаться: {i}"} for i in ids],
            ensure_ascii=False,
        )


def _app(tmp_path: Path, daily_total: int = 1000, daily_per_ip: int = 1000):
    """An app with its own store and budget, provider set to EchoProvider.

    Mirrors the pattern in test_product_endpoint.py: the lifespan
    rebuilds the store and the budget on startup, so they are installed
    through a callable run inside the client context, not before it.
    """
    from fastapi.testclient import TestClient
    from app.main import app
    from app.budget import BudgetManager
    from app.search import SearchService
    from app.store import SQLiteStore

    db_path = tmp_path / "prewarm.db"

    def install():
        store = SQLiteStore(str(db_path))
        budget = BudgetManager(store, daily_total=daily_total, daily_per_ip=daily_per_ip,
                               daily_llm_total=1000, daily_llm_per_ip=1000)
        app.state.store = store
        app.state.budget = budget
        app.state.service = SearchService(
            store, budget, app.state.registry, cache_ttl=3600, default_source="satu"
        )
        app.state.llm = EchoProvider()
        return store, budget

    return app, TestClient(app), install


# --- 1. no OWNER_TOKEN -------------------------------------------------------

def test_without_owner_token_refuses_before_any_request(monkeypatch) -> None:
    monkeypatch.delenv("OWNER_TOKEN", raising=False)

    called = False

    async def _boom(*args, **kwargs):
        nonlocal called
        called = True
        raise AssertionError("warm_up must not run without OWNER_TOKEN")

    monkeypatch.setattr("app.prewarm_runner.warm_up", _boom)
    monkeypatch.setattr("app.prewarm_runner.pin_only", _boom)

    assert main([]) == 1
    assert main(["--no-pin"]) == 1
    assert main(["--pin-only"]) == 1
    assert called is False


def test_blank_owner_token_also_refuses(monkeypatch) -> None:
    """Whitespace-only is not a token: `.strip()` must catch it."""
    monkeypatch.setenv("OWNER_TOKEN", "   ")
    assert main([]) == 1


# --- 2. a degraded/empty query is not pinned; the old pin survives ----------

@pytest.mark.asyncio
async def test_a_degraded_query_does_not_overwrite_the_old_pin(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("OWNER_TOKEN", "owner-secret")
    app, client, install = _app(tmp_path)
    # An unknown city degrades deterministically regardless of budget or
    # owner bypass - the owner token only waives the live-search *limit*,
    # it cannot invent coordinates for a city that is not in the table.
    demo = DemoQuery("напитки", "Нигде-Такого-Города", source="satu")

    with client:
        store, _budget = install()
        service = app.state.service
        key = resolved_cache_key(service, demo)

        # An old, good pinned answer already sits under this key.
        store.cache_put(key, {"suppliers": [{"supplier_id": "old", "name": "Старый"}]}, 60)
        store.cache_pin(key)

        results = await warm_up(app, queries=(demo,), pin=True)

    assert len(results) == 1
    result = results[0]
    assert result.pinned is False
    assert result.skip_reason  # some explanation, not pinned silently

    # The old pinned entry must be untouched.
    survived = app.state.store.cache_get(key)
    assert survived is not None
    assert survived["payload"]["suppliers"][0]["supplier_id"] == "old"
    assert survived["is_pinned"] == 1 or bool(survived.get("is_pinned"))


@pytest.mark.asyncio
async def test_a_healthy_query_is_pinned(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("OWNER_TOKEN", "owner-secret")
    app, client, install = _app(tmp_path)
    demo = DemoQuery("напитки", "Алматы", source="satu")

    with client:
        install()
        results = await warm_up(app, queries=(demo,), pin=True)

    assert len(results) == 1
    result = results[0]
    assert result.suppliers > 0
    assert result.pinned is True
    assert result.skip_reason == ""


# --- 3. final table / exit code ---------------------------------------------

def test_exit_code_is_nonzero_when_not_all_queries_pinned(monkeypatch) -> None:
    import app.prewarm_runner as runner
    from app.prewarm_runner import WarmResult

    monkeypatch.setenv("OWNER_TOKEN", "owner-secret")

    async def _fake_warm_up(app, pin=True):
        return [
            WarmResult(query="a", city="Алматы", suppliers=3, with_phone=3, why_lines=3, pinned=True),
            WarmResult(query="b", city="Алматы", suppliers=0, with_phone=0, why_lines=0,
                       pinned=False, skip_reason="пустая выдача"),
        ]

    monkeypatch.setattr(runner, "warm_up", _fake_warm_up)
    assert main([]) == 1


def test_exit_code_is_zero_when_all_queries_pinned(monkeypatch) -> None:
    import app.prewarm_runner as runner
    from app.prewarm_runner import WarmResult

    monkeypatch.setenv("OWNER_TOKEN", "owner-secret")

    async def _fake_warm_up(app, pin=True):
        return [
            WarmResult(query="a", city="Алматы", suppliers=3, with_phone=3, why_lines=3, pinned=True),
        ]

    monkeypatch.setattr(runner, "warm_up", _fake_warm_up)
    assert main([]) == 0


def test_no_pin_mode_exits_zero_even_with_a_degraded_query(monkeypatch) -> None:
    """--no-pin never pins, so "not all pinned" is not a failure there."""
    import app.prewarm_runner as runner
    from app.prewarm_runner import WarmResult

    monkeypatch.setenv("OWNER_TOKEN", "owner-secret")

    async def _fake_warm_up(app, pin=True):
        assert pin is False
        return [
            WarmResult(query="a", city="Алматы", pinned=False, skip_reason="пустая выдача"),
        ]

    monkeypatch.setattr(runner, "warm_up", _fake_warm_up)
    assert main(["--no-pin"]) == 0


# --- 4. cache_put keeps the higher of old/new is_pinned ---------------------

def test_cache_put_does_not_unpin_on_a_plain_rewrite(tmp_path) -> None:
    from app.store import SQLiteStore

    store = SQLiteStore(str(tmp_path / "pin.db"))
    store.cache_put("k", {"suppliers": []}, 60)
    store.cache_pin("k")
    assert store.cache_is_pinned("k") is True

    # A plain re-fetch under the same key, the way search()/cache_put()
    # upserts after a live call - pinned must NOT flip is_pinned=False.
    store.cache_put("k", {"suppliers": [{"supplier_id": "s1"}]}, 60)
    assert store.cache_is_pinned("k") is True


def test_cache_put_can_still_pin_on_first_write(tmp_path) -> None:
    from app.store import SQLiteStore

    store = SQLiteStore(str(tmp_path / "pin2.db"))
    store.cache_put("k", {"suppliers": []}, 60, pinned=True)
    assert store.cache_is_pinned("k") is True


# --- 5. --pin-only: both halves required, no network, no LLM ---------------

@pytest.mark.asyncio
async def test_pin_only_pins_when_both_halves_are_cached(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("OWNER_TOKEN", "owner-secret")
    app, client, install = _app(tmp_path)
    demo = DemoQuery("напитки", "Алматы", source="satu")

    with client:
        install()
        service = app.state.service
        store = app.state.store
        key = resolved_cache_key(service, demo)
        store.cache_put(key, {"suppliers": [{"supplier_id": "s1", "name": "A", "phone": "+7"}]}, 60)
        store.cache_put(f"{key}:why", {"s1": "строка"}, 60)

        results = await pin_only(app, (demo,))

    assert len(results) == 1
    assert results[0].pinned is True
    assert results[0].suppliers == 1
    assert results[0].with_phone == 1
    assert results[0].why_lines == 1
    assert app.state.store.cache_is_pinned(key) is True
    assert app.state.store.cache_is_pinned(f"{key}:why") is True


@pytest.mark.asyncio
async def test_pin_only_refuses_without_the_why_half(tmp_path, monkeypatch) -> None:
    """@security's required test: the supplier half alone is not enough."""
    monkeypatch.setenv("OWNER_TOKEN", "owner-secret")
    app, client, install = _app(tmp_path)
    demo = DemoQuery("напитки", "Алматы", source="satu")

    with client:
        install()
        service = app.state.service
        store = app.state.store
        key = resolved_cache_key(service, demo)
        store.cache_put(key, {"suppliers": [{"supplier_id": "s1"}]}, 60)
        # No ":why" entry written.

        results = await pin_only(app, (demo,))

    assert results[0].pinned is False
    assert "почему" in results[0].skip_reason
    assert app.state.store.cache_is_pinned(key) is False


@pytest.mark.asyncio
async def test_pin_only_refuses_a_query_missing_from_the_cache_entirely(
    tmp_path, monkeypatch
) -> None:
    monkeypatch.setenv("OWNER_TOKEN", "owner-secret")
    app, client, install = _app(tmp_path)
    demo = DemoQuery("напитки", "Алматы", source="satu")

    with client:
        install()
        results = await pin_only(app, (demo,))

    assert results[0].pinned is False
    assert results[0].skip_reason


@pytest.mark.asyncio
async def test_pin_only_refuses_an_empty_why_payload(tmp_path, monkeypatch) -> None:
    """A ':why' row that exists but holds an empty dict is still "no lines"."""
    monkeypatch.setenv("OWNER_TOKEN", "owner-secret")
    app, client, install = _app(tmp_path)
    demo = DemoQuery("напитки", "Алматы", source="satu")

    with client:
        install()
        service = app.state.service
        store = app.state.store
        key = resolved_cache_key(service, demo)
        store.cache_put(key, {"suppliers": [{"supplier_id": "s1"}]}, 60)
        store.cache_put(f"{key}:why", {}, 60)

        results = await pin_only(app, (demo,))

    assert results[0].pinned is False


def test_pin_only_cli_mode_does_not_touch_the_network(monkeypatch) -> None:
    """`--pin-only` must go through app.prewarm_runner.pin_only, never warm_up."""
    import app.prewarm_runner as runner

    monkeypatch.setenv("OWNER_TOKEN", "owner-secret")

    warm_up_called = False

    async def _boom_warm_up(*args, **kwargs):
        nonlocal warm_up_called
        warm_up_called = True
        raise AssertionError("--pin-only must not call warm_up")

    async def _fake_pin_only(app, queries):
        from app.prewarm_runner import WarmResult
        return [WarmResult(query=q.query, city=q.city, suppliers=1, with_phone=1,
                           why_lines=1, pinned=True) for q in queries]

    monkeypatch.setattr(runner, "warm_up", _boom_warm_up)
    monkeypatch.setattr(runner, "pin_only", _fake_pin_only)

    assert main(["--pin-only"]) == 0
    assert warm_up_called is False


def test_pin_only_with_an_unknown_query_name_fails_closed(monkeypatch) -> None:
    monkeypatch.setenv("OWNER_TOKEN", "owner-secret")
    assert main(["--pin-only", "не наш запрос — Нигде"]) == 1


def test_select_queries_accepts_the_published_strings() -> None:
    from app.prewarm import DEMO_QUERIES

    selected = _select_queries([demo_query_strings()[0]])
    assert selected == (DEMO_QUERIES[0],)


def test_select_queries_with_nothing_means_all() -> None:
    from app.prewarm import DEMO_QUERIES

    assert _select_queries([]) == DEMO_QUERIES
    assert _select_queries(None) == DEMO_QUERIES


def test_select_queries_rejects_an_unknown_name() -> None:
    assert _select_queries(["совсем не то"]) is None


# --- resolved_cache_key matches what search() itself writes under ----------

@pytest.mark.asyncio
async def test_resolved_cache_key_matches_the_one_search_writes(tmp_path, monkeypatch) -> None:
    """@devops's warning: a hand-rolled key would miss the record search() wrote."""
    monkeypatch.setenv("OWNER_TOKEN", "owner-secret")
    app, client, install = _app(tmp_path)
    demo = DemoQuery("напитки", "Алматы", source="satu")

    with client:
        install()
        service = app.state.service
        predicted_key = resolved_cache_key(service, demo)
        outcome = await service.search(demo.query, demo.city, "127.0.0.1",
                                       source=demo.source, limit=50, bypass_cache=True)

    assert outcome.cache_key == predicted_key
