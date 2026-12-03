# Copyright (c) 2026 Daniil Apukhtin. Provided for evaluation purposes only. All rights reserved. See LICENSE.
"""Tests for the two defects the live run exposed.

The 2GIS Places API answers HTTP 200 with an error inside the body, and it
knows neither the `text` parameter nor a city name in `city_id`. A run that
only looks at the HTTP status turns every one of those refusals into an
empty list, which the user reads as "no suppliers found".

The LLM providers are reasoning models: they write their reasoning first
and the answer after, so a small token budget ends the response before the
answer exists and the message carries no content at all.
"""
from __future__ import annotations

import json
from typing import Any

import pytest

from app.adapters.twogis import MAX_PAGE_SIZE, TwoGisLiveAdapter
from app.llm_fallback import MAX_TOKENS, LLMUnavailable, MiniMaxProvider


class _Response:
    def __init__(self, payload: dict[str, Any], status_code: int = 200) -> None:
        self._payload = payload
        self.status_code = status_code

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")

    def json(self) -> dict[str, Any]:
        return self._payload


class _Client:
    """Records the requests and answers with the queued payloads."""

    def __init__(self, payloads: list[dict[str, Any]]) -> None:
        self.payloads = payloads
        self.requests: list[dict[str, Any]] = []

    async def __aenter__(self) -> "_Client":
        return self

    async def __aexit__(self, *exc: object) -> None:
        return None

    async def get(self, _url: str, **kwargs: Any) -> _Response:
        self.requests.append(kwargs.get("params") or {})
        payload = self.payloads[min(len(self.requests) - 1, len(self.payloads) - 1)]
        return _Response(payload)


class _Transport:
    def __init__(self, client: _Client) -> None:
        self.client = client

    def __call__(self, *args: Any, **kwargs: Any) -> _Client:
        return self.client


def _items(names: list[str]) -> dict[str, Any]:
    return {
        "meta": {"code": 200},
        "result": {"items": [{"name": n, "address_name": "ул. Тестовая, 1"} for n in names]},
    }


@pytest.mark.asyncio
async def test_the_search_parameter_is_q_and_the_city_is_a_point(monkeypatch: Any) -> None:
    """The request must carry q=, point= and a page size the key accepts."""
    client = _Client([_items(["Магазин овощей"])])
    monkeypatch.setattr("httpx.AsyncClient", _Transport(client))
    adapter = TwoGisLiveAdapter(api_key="k", base_url="https://example.invalid/3.0")

    await adapter.asearch("овощи", "Алматы", limit=20)

    params = client.requests[0]
    assert params["q"] == "овощи"
    assert "text" not in params, "2GIS ignores an unknown parameter and answers with the catalog head"
    # The point is longitude,latitude - the reference table stores the other way.
    assert params["point"] == "76.889709,43.238949"
    assert params["radius"] == "10000"
    assert "city_id" not in params, "city_id must be a number, a city name is refused"
    assert params["page_size"] <= MAX_PAGE_SIZE


@pytest.mark.asyncio
async def test_a_refused_request_is_not_an_empty_result(monkeypatch: Any) -> None:
    """meta.code 400 means the request was refused, not that nothing was found."""
    refused = {
        "meta": {
            "code": 400,
            "error": {"message": "'city_id' parameter is invalid", "type": "incorrectParams"},
        },
        "result": {"items": []},
    }
    client = _Client([refused])
    monkeypatch.setattr("httpx.AsyncClient", _Transport(client))
    adapter = TwoGisLiveAdapter(api_key="k", base_url="https://example.invalid/3.0")

    with pytest.raises(Exception) as excinfo:
        await adapter.asearch("овощи", "Алматы", limit=20)
    assert "400" in str(excinfo.value)


@pytest.mark.asyncio
async def test_nothing_found_is_an_empty_result(monkeypatch: Any) -> None:
    """meta.code 404 with itemNotFound means the query matched nothing."""
    empty = {
        "meta": {"code": 404, "error": {"message": "Results not found", "type": "itemNotFound"}},
        "result": {"items": []},
    }
    client = _Client([empty])
    monkeypatch.setattr("httpx.AsyncClient", _Transport(client))
    adapter = TwoGisLiveAdapter(api_key="k", base_url="https://example.invalid/3.0")

    assert await adapter.asearch("мука", "Алматы", limit=20) == []


@pytest.mark.asyncio
async def test_more_than_one_page_is_collected(monkeypatch: Any) -> None:
    """page_size is capped at ten, so more items need a second page."""
    client = _Client([
        _items([f"Магазин {i}" for i in range(10)]),
        _items([f"Лавка {i}" for i in range(10)]),
    ])
    monkeypatch.setattr("httpx.AsyncClient", _Transport(client))
    adapter = TwoGisLiveAdapter(api_key="k", base_url="https://example.invalid/3.0")

    records = await adapter.asearch("овощи", "Алматы", limit=20)

    assert len(records) == 20
    assert len(client.requests) == 2
    assert "page" not in client.requests[0]
    assert client.requests[1]["page"] == 2


@pytest.mark.asyncio
async def test_only_the_top_suppliers_go_to_the_model(monkeypatch: Any) -> None:
    """A long list does not fit into the token budget and does not parse.

    The model writes its reasoning before the JSON array, so with twenty
    suppliers the answer comes back cut in the middle and the field stays
    empty without any visible error. Ten lines parse every time.
    """
    from app import main as app_main

    seen: list[int] = []

    class _Provider:
        async def summarize(self, prompt: str, slot: Any = None) -> str:
            seen.append(prompt.count("supplier_id="))
            return "[]"

    monkeypatch.setattr(app_main.app.state, "llm", _Provider(), raising=False)
    monkeypatch.setattr(app_main.app.state, "budget", _FakeBudget(), raising=False)
    assert app_main.WHY_CONTACT_LIMIT == 10

    suppliers = [{"supplier_id": f"s{i}", "name": f"Поставщик {i}"} for i in range(25)]
    request = _FakeRequest()
    await app_main._why_contact_for(suppliers, request)

    assert seen == [10], "the model must only see the first ten suppliers"


class _FakeRequest:
    """The smallest request the budget and the client ip need."""

    client = None
    headers: dict = {}

    def __init__(self) -> None:
        self.client = None
        self.headers = {}


class _FakeDecision:
    allowed = True


class _FakeBudget:
    """A budget that always allows one more question."""

    def reserve_llm(self, ip: str, token: str | None) -> _FakeDecision:
        return _FakeDecision()


def test_the_city_is_read_from_either_shape_of_adm_div() -> None:
    """The live API sends adm_div as a list of divisions, not as an object.

    With the sub-fields requested - items.adm_div.city and
    items.adm_div.country - the API answers with a list of divisions, each
    with a type. The fixture shape is an object. Both must give the city.
    """
    adapter = TwoGisLiveAdapter(api_key="k", base_url="https://example.invalid/3.0")

    as_list = adapter._city_of({
        "adm_div": [
            {"id": "4", "name": "Казахстан", "type": "country"},
            {"id": "7", "name": "Алматы", "type": "region"},
            {"id": "8", "name": "Алматы", "type": "city"},
        ],
    })
    as_object = adapter._city_of({"adm_div": {"city": {"name": "Астана"}}})
    as_plain = adapter._city_of({"adm_div": {"city": "Астана"}})
    missing = adapter._city_of({"adm_div": None})

    assert as_list == "Алматы"
    assert as_object == "Астана"
    assert as_plain == "Астана"
    assert missing is None


@pytest.mark.asyncio
async def test_a_reasoning_model_without_content_reports_the_budget(monkeypatch: Any) -> None:
    """No content with finish_reason=length is a budget problem, not a shape problem."""
    payload = {
        "choices": [{
            "finish_reason": "length",
            "index": 0,
            "message": {"role": "assistant", "reasoning_content": "the model thought"},
        }],
        "usage": {"total_tokens": MAX_TOKENS},
    }

    class _Client:
        async def __aenter__(self) -> "_Client":
            return self

        async def __aexit__(self, *exc: object) -> None:
            return None

        async def post(self, *args: Any, **kwargs: Any) -> _Response:
            self.sent = kwargs.get("json") or {}
            return _Response(payload)

    client = _Client()
    monkeypatch.setattr("httpx.AsyncClient", lambda *a, **k: client)
    provider = MiniMaxProvider(base_url="https://example.invalid/v1", api_key="k", model="m")

    with pytest.raises(LLMUnavailable) as excinfo:
        await provider.summarize("prompt")
    assert "token budget" in excinfo.value.reason
    assert client.sent["max_tokens"] == MAX_TOKENS
    assert MAX_TOKENS > 500
