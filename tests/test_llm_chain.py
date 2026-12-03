# Copyright (c) 2026 Daniil Apukhtin. Provided for evaluation purposes only. All rights reserved. See LICENSE.
"""Tests for the LLM provider chain, the 503 path and the LLM budget."""

from __future__ import annotations

import asyncio
import os
import sys
from pathlib import Path

import httpx
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.budget import BudgetManager  # noqa: E402
from app.llm import LLMProvider, MockLLMProvider  # noqa: E402
from app.llm_fallback import (  # noqa: E402
    PROVIDER_MINIMAX,
    PROVIDER_MOCK,
    PROVIDER_OPENCODE_GO,
    FallbackLLMProvider,
    LLMUnavailable,
    MiniMaxProvider,
    OpenCodeGoProvider,
    build_opencode_go_provider,
    build_provider_chain,
)
from app.store import SQLiteStore  # noqa: E402


class _StubProvider(LLMProvider):
    """A provider that either answers or fails, for chain-order tests."""

    def __init__(self, name: str, fail: bool = False, text: str = "ok"):
        super().__init__()
        self.name = name
        self.fail = fail
        self.text = text
        self.calls = 0

    async def summarize(self, prompt: str) -> str:
        self.calls += 1
        if self.fail:
            raise LLMUnavailable(self.name, "HTTP 429")
        self.last_telemetry = {"provider": self.name, "model": "stub"}
        return self.text


# --- chain behaviour -------------------------------------------------------
def test_chain_returns_first_success():
    primary = _StubProvider(PROVIDER_MINIMAX, fail=True)
    secondary = _StubProvider(PROVIDER_OPENCODE_GO, text="from fallback")
    chain = FallbackLLMProvider(providers=[primary, secondary])

    assert asyncio.run(chain.summarize("p")) == "from fallback"
    assert primary.calls == 1
    assert secondary.calls == 1


def test_each_failed_attempt_is_logged_not_only_the_last(caplog) -> None:
    """@security: MiniMax failing silently before OpenCode Go's 429 left no
    trace anywhere of *why* MiniMax was skipped. Both reasons must now
    reach the log, not just the last provider's."""
    import logging

    primary = _StubProvider(PROVIDER_MINIMAX, fail=True)
    secondary = _StubProvider(PROVIDER_OPENCODE_GO, fail=True)
    chain = FallbackLLMProvider(providers=[primary, secondary])

    with caplog.at_level(logging.WARNING, logger="app.llm_fallback"):
        with pytest.raises(LLMUnavailable):
            asyncio.run(chain.summarize("p"))

    text = caplog.text
    assert PROVIDER_MINIMAX in text and "HTTP 429" in text
    assert PROVIDER_OPENCODE_GO in text


def test_chain_reports_the_provider_that_answered():
    """Telemetry must name the provider that answered, for the front end."""
    primary = _StubProvider(PROVIDER_MINIMAX, fail=True)
    secondary = _StubProvider(PROVIDER_OPENCODE_GO, text="from fallback")
    chain = FallbackLLMProvider(providers=[primary, secondary])

    asyncio.run(chain.summarize("p"))
    assert chain.last_telemetry["provider"] == PROVIDER_OPENCODE_GO


def test_chain_raises_when_every_provider_fails():
    primary = _StubProvider(PROVIDER_MINIMAX, fail=True)
    secondary = _StubProvider(PROVIDER_OPENCODE_GO, fail=True)
    chain = FallbackLLMProvider(providers=[primary, secondary])

    with pytest.raises(LLMUnavailable):
        asyncio.run(chain.summarize("p"))


def test_chain_never_swallows_the_error_type():
    """A total failure must surface as LLMUnavailable, not as a raw HTTP error."""
    primary = _StubProvider(PROVIDER_MINIMAX, fail=True)
    chain = FallbackLLMProvider(providers=[primary])

    with pytest.raises(LLMUnavailable) as excinfo:
        asyncio.run(chain.summarize("p"))
    assert excinfo.value.provider == PROVIDER_MINIMAX
    assert excinfo.value.reason == "HTTP 429"


# --- provider names --------------------------------------------------------
def test_provider_names_match_the_front_end_contract():
    """The front end compares telemetry.provider against these exact strings."""
    assert PROVIDER_MINIMAX == "minimax"
    assert PROVIDER_OPENCODE_GO == "opencode_go"
    assert PROVIDER_MOCK == "mock"


def test_opencode_go_provider_reports_its_own_name():
    provider = OpenCodeGoProvider(api_key="k", model="minimax-m3.1-flash")
    assert provider.name == PROVIDER_OPENCODE_GO


def test_minimax_provider_reports_its_own_name():
    provider = MiniMaxProvider(base_url="https://example.invalid/v1", api_key="k", model="m")
    assert provider.name == PROVIDER_MINIMAX


# --- OpenCode Go transport -------------------------------------------------
def test_opencode_go_picks_the_messages_transport_for_minimax_m3():
    """minimax-m3 is served over the Anthropic-style endpoint."""
    provider = OpenCodeGoProvider(api_key="k", model="minimax-m3")
    assert provider.transport == "messages"
    assert provider.base_url.endswith("/anthropic/v1")
    headers = provider._headers()
    assert "x-api-key" in headers
    assert "x-opencode-session" in headers


def test_opencode_go_picks_the_chat_completions_transport_for_the_flash_model():
    provider = OpenCodeGoProvider(api_key="k", model="minimax-m3.1-flash")
    assert provider.transport == "chat-completions"
    assert provider.base_url.endswith("/openai/v1")
    headers = provider._headers()
    assert headers["Authorization"].startswith("Bearer ")
    assert "x-opencode-session" in headers


def test_opencode_go_session_header_is_unique_per_call():
    provider = OpenCodeGoProvider(api_key="k", model="minimax-m3.1-flash")
    first = provider._headers()["x-opencode-session"]
    second = provider._headers()["x-opencode-session"]
    assert first != second


# --- secret hygiene --------------------------------------------------------
def test_failure_message_carries_no_url_key_or_body():
    """@security: no base URL, no key and no provider body in the message."""
    exc = LLMUnavailable(PROVIDER_OPENCODE_GO, "HTTP 500")
    text = str(exc)
    # A status code is useful and harmless; a URL or a key is not.
    assert "://" not in text
    assert "opencode.ai" not in text
    assert "api.minimax" not in text
    assert "Bearer" not in text
    assert "key" not in text.lower()


def test_provider_failure_does_not_leak_the_request_url():
    """The raised exception must not carry the URL that was called."""
    provider = MiniMaxProvider(
        base_url="https://api.minimax.io/v1",
        api_key="super-secret-key",
        model="some-model",
    )

    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused", request=request)

    transport = httpx.MockTransport(handler)
    original = httpx.AsyncClient

    def patched(*args, **kwargs):
        kwargs["transport"] = transport
        return original(*args, **kwargs)

    httpx.AsyncClient = patched
    try:
        with pytest.raises(LLMUnavailable) as excinfo:
            asyncio.run(provider.summarize("hello"))
    finally:
        httpx.AsyncClient = original

    message = str(excinfo.value)
    assert "super-secret-key" not in message
    assert "api.minimax.io" not in message


# --- chain construction ----------------------------------------------------
def test_provider_chain_prefers_minimax_by_default(monkeypatch):
    monkeypatch.setenv("LLM_PROVIDER", "auto")
    monkeypatch.setenv("MINIMAX_BASE_URL", "https://example.invalid/v1")
    monkeypatch.setenv("MINIMAX_API_KEY", "k")
    monkeypatch.setenv("MINIMAX_MODEL", "m")
    monkeypatch.setenv("OPENCODE_GO_API_KEY", "k2")

    chain = build_provider_chain()
    assert isinstance(chain, FallbackLLMProvider)
    assert [p.name for p in chain.providers] == [PROVIDER_MINIMAX, PROVIDER_OPENCODE_GO]


def test_provider_chain_can_put_opencode_go_first(monkeypatch):
    """@product decided the demo should not depend on the team's quota."""
    monkeypatch.setenv("LLM_PROVIDER", "opencode_go")
    monkeypatch.setenv("MINIMAX_BASE_URL", "https://example.invalid/v1")
    monkeypatch.setenv("MINIMAX_API_KEY", "k")
    monkeypatch.setenv("MINIMAX_MODEL", "m")
    monkeypatch.setenv("OPENCODE_GO_API_KEY", "k2")

    chain = build_provider_chain()
    assert [p.name for p in chain.providers] == [PROVIDER_OPENCODE_GO, PROVIDER_MINIMAX]


def test_provider_chain_never_includes_the_mock_in_a_live_chain(monkeypatch):
    """The mock would silently replace a real comparison with a canned text."""
    monkeypatch.setenv("LLM_PROVIDER", "auto")
    monkeypatch.setenv("MINIMAX_BASE_URL", "https://example.invalid/v1")
    monkeypatch.setenv("MINIMAX_API_KEY", "k")
    monkeypatch.setenv("MINIMAX_MODEL", "m")
    monkeypatch.setenv("OPENCODE_GO_API_KEY", "k2")

    chain = build_provider_chain()
    assert all(p.name != PROVIDER_MOCK for p in chain.providers)


def test_provider_chain_is_mock_when_nothing_is_configured(monkeypatch):
    monkeypatch.setenv("LLM_PROVIDER", "auto")
    monkeypatch.delenv("MINIMAX_API_KEY", raising=False)
    monkeypatch.delenv("MINIMAX_MODEL", raising=False)
    monkeypatch.delenv("OPENCODE_GO_API_KEY", raising=False)

    assert isinstance(build_provider_chain(), MockLLMProvider)


def test_opencode_go_provider_is_none_without_a_key(monkeypatch):
    monkeypatch.delenv("OPENCODE_GO_API_KEY", raising=False)
    assert build_opencode_go_provider() is None


def test_opencode_go_falls_back_to_the_flash_model_for_an_unknown_id(monkeypatch):
    """An id OpenCode Go does not serve would fail at request time."""
    monkeypatch.setenv("OPENCODE_GO_API_KEY", "k")
    monkeypatch.setenv("MINIMAX_MODEL", "some-other-model")
    provider = build_opencode_go_provider()
    assert provider.model == "minimax-m3.1-flash"


def test_opencode_go_honours_an_explicitly_pinned_model(monkeypatch):
    monkeypatch.setenv("OPENCODE_GO_API_KEY", "k")
    monkeypatch.setenv("OPENCODE_GO_MODEL", "minimax-m3")
    provider = build_opencode_go_provider()
    assert provider.model == "minimax-m3"
    assert provider.transport == "messages"


# --- LLM budget ------------------------------------------------------------
def test_llm_budget_blocks_when_the_daily_total_is_exhausted(tmp_path):
    store = SQLiteStore(str(tmp_path / "t.db"))
    budget = BudgetManager(store, daily_llm_total=2, daily_llm_per_ip=10)

    assert budget.check_llm("1.2.3.4").allowed
    budget.consume_llm("1.2.3.4")
    assert budget.check_llm("1.2.3.4").allowed
    budget.consume_llm("1.2.3.4")

    decision = budget.check_llm("1.2.3.4")
    assert not decision.allowed
    assert "all users" in decision.reason


def test_llm_budget_blocks_per_ip(tmp_path):
    store = SQLiteStore(str(tmp_path / "t.db"))
    budget = BudgetManager(store, daily_llm_total=100, daily_llm_per_ip=1)

    assert budget.check_llm("1.2.3.4").allowed
    budget.consume_llm("1.2.3.4")

    assert not budget.check_llm("1.2.3.4").allowed
    assert budget.check_llm("5.6.7.8").allowed


def test_llm_budget_does_not_grant_the_owner_a_bypass(tmp_path):
    """@security: the owner must not be able to spend the quota without limit."""
    store = SQLiteStore(str(tmp_path / "t.db"))
    budget = BudgetManager(store, daily_llm_total=1, daily_llm_per_ip=1)

    budget.consume_llm("1.2.3.4")
    decision = budget.check_llm("1.2.3.4", owner_token="some-owner-token")
    assert not decision.allowed


def test_llm_budget_is_separate_from_the_live_search_budget(tmp_path):
    store = SQLiteStore(str(tmp_path / "t.db"))
    budget = BudgetManager(store, daily_total=5, daily_per_ip=2,
                           daily_llm_total=100, daily_llm_per_ip=50)

    budget.consume_llm("1.2.3.4")
    # The live-search counters are untouched by an LLM call.
    assert budget.check("1.2.3.4").total_used == 0
    assert budget.check_llm("1.2.3.4").total_used == 1
