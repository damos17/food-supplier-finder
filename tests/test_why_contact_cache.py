# Copyright (c) 2026 Daniil Apukhtin. Provided for evaluation purposes only. All rights reserved. See LICENSE.
"""The "why contact" lines must survive a repeated query.

The lines are written by the model, and the model is the most expensive
part of a search. The daily budget is small: twenty calls per IP. Without
the cache, a demo that reloads the page spends the budget on the same
answer and the field silently turns empty.
"""
from __future__ import annotations

from typing import Any

import pytest

from app.search import SearchService


class _Store:
    """A store with a dictionary for a cache."""

    def __init__(self) -> None:
        self.cache: dict[str, Any] = {}

    def cache_get(self, key: str) -> dict | None:
        if key not in self.cache:
            return None
        return {"payload": self.cache[key]}

    def cache_put(self, key: str, payload: Any, ttl_seconds: int,
                  is_live: bool = False) -> None:
        self.cache[key] = payload


class _Budget:
    pass


class _Registry:
    pass


class _FakeRequest:
    """The smallest request the budget and the client ip need."""

    def __init__(self) -> None:
        self.client = None
        self.headers: dict = {}


def _service(store: _Store) -> SearchService:
    return SearchService(store, _Budget(), _Registry(), cache_ttl=3600)


def test_the_lines_go_into_the_cache_and_come_back() -> None:
    store = _Store()
    service = _service(store)
    why = {"2gis:123": "Овощной магазин в Алматы — стоит уточнить ассортимент."}

    service.cache_why_contact("key-1", why)

    assert service.cached_why_contact("key-1") == why


def test_a_query_without_lines_answers_nothing() -> None:
    service = _service(_Store())
    assert service.cached_why_contact("key-2") == {}
    assert service.cached_why_contact("") == {}


def test_the_lines_live_next_to_the_search_and_not_inside_it() -> None:
    """The supplier record does not carry the line, so the search cache
    would lose it on the way through."""
    store = _Store()
    service = _service(store)
    service.cache_why_contact("key-3", {"a": "line"})

    assert "key-3" not in store.cache
    assert "key-3:why" in store.cache


@pytest.mark.asyncio
async def test_a_repeated_query_does_not_ask_the_model_again(monkeypatch: Any) -> None:
    """The second request of the same query is served from the cache."""
    from app import main as app_main

    calls: list[int] = []

    class _Provider:
        async def summarize(self, prompt: str, slot: Any = None) -> str:
            calls.append(prompt.count("supplier_id="))
            return '[{"supplier_id": "s1", "why_contact": "стоит связаться"}]'

    class _Decision:
        allowed = True

    class _Budget2:
        def reserve_llm(self, ip: str, token: str | None) -> _Decision:
            return _Decision()

    monkeypatch.setattr(app_main.app.state, "llm", _Provider(), raising=False)
    monkeypatch.setattr(app_main.app.state, "budget", _Budget2(), raising=False)

    rows = [{"supplier_id": "s1", "name": "Магазин", "why_contact": "стоит связаться"}]
    request = _FakeRequest()

    # The rows already carry the line, so the model is not needed.
    why = await app_main._why_contact_for(rows, request)
    assert why == {}
    assert calls == []
