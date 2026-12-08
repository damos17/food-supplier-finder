# Copyright (c) 2026 Daniil Apukhtin. Provided for evaluation purposes only. All rights reserved. See LICENSE.
"""LLM provider chain: MiniMax -> OpenCode Go -> (no output).

Why a chain: the demo must not degrade when the primary provider runs out of
quota. The chain is ordered by preference; every provider is tried in turn and
the first success wins.

Providers and the endpoint each one actually speaks, verified live against
`GET https://opencode.ai/zen/go/v1/models` and by calling both APIs:

  MiniMax direct   OpenAI format   https://api.minimax.io/v1/chat/completions
  OpenCode Go      the model list reports a different API per model:
      minimax-m3         -> "messages"         -> https://opencode.ai/inference/go/anthropic/v1
      minimax-m3.1-flash -> "chat-completions" -> https://opencode.ai/inference/go/openai/v1
  Both OpenCode Go endpoints require an `x-opencode-session` header.

Model IDs are never guessed: `resolve_models()` asks the provider and the
resolved IDs are what the app uses. `OPENCODE_GO_MODEL` may pin one.

Secret hygiene: no base URL, API key or provider response body ever reaches
a log line, an exception message or an HTTP response body. Failures are
reported as a short reason plus the provider name.
"""

from __future__ import annotations

import logging
import os
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Callable

import httpx

from .llm import LLMProvider, MockLLMProvider

log = logging.getLogger(__name__)

# Provider names reported in telemetry. The front end keys off these exact
# strings to decide whether to show the "fallback assistant" note.
PROVIDER_MINIMAX = "minimax"
PROVIDER_OPENCODE_GO = "opencode_go"
PROVIDER_MOCK = "mock"

DEFAULT_MINIMAX_BASE_URL = "https://api.minimax.io/v1"
OPENCODE_GO_MODELS_URL = "https://opencode.ai/zen/go/v1/models"
OPENCODE_GO_ANTHROPIC_BASE_URL = "https://opencode.ai/inference/go/anthropic/v1"
OPENCODE_GO_OPENAI_BASE_URL = "https://opencode.ai/inference/go/openai/v1"

# Models OpenCode Go serves, with the API each one speaks. Filled in from the
# live /v1/models response; kept here so the app can pick the right transport
# without a network call on every request.
OPENCODE_GO_MODEL_TRANSPORT: dict[str, str] = {
    "minimax-m3": "messages",
    "minimax-m3.1-flash": "chat-completions",
}


class LLMUnavailable(Exception):
    """Every provider in the chain failed.

    The message is safe to log and to return to the client: it carries the
    provider name and a short reason, never a URL, a key or a response body.
    """

    def __init__(self, provider: str, reason: str) -> None:
        super().__init__(f"LLM provider {provider} failed: {reason}")
        self.provider = provider
        self.reason = reason


# How many tokens a request may use. The reasoning models write their
# reasoning first and the answer after, so a small budget runs out before
# the answer exists and the response carries no content at all. Measured on
# MiniMax-M3.1-Flash: at 500 tokens a long verification prompt came back
# without content about half the time, at 1500 it does not.
MAX_TOKENS = 2000

# How long a provider may take. The reasoning models spend most of the
# time on the reasoning, and a request with ten suppliers needs more than
# the thirty seconds of the plain HTTP timeout: measured, the answer for
# ten suppliers arrives between twenty and forty seconds. The timeout is
# configurable so a slow provider can be given more room without a code
# change.
LLM_TIMEOUT = float(os.getenv("LLM_TIMEOUT_SECONDS", "90"))


def _reason_of(data: Any) -> str:
    """A short, safe reason from a response that has no content.

    The provider name, the finish reason and the usage counters are safe to
    log. The body of the response is not: it may carry the prompt.
    """
    try:
        choice = (data.get("choices") or [{}])[0]
    except (AttributeError, IndexError, TypeError):
        return "unexpected response shape"
    finish = choice.get("finish_reason")
    if finish == "length":
        return "the model used up its token budget before answering"
    if finish:
        return f"the model stopped with reason {finish}"
    return "unexpected response shape"


def _safe_reason(exc: Exception) -> str:
    """Short, non-leaking description of a provider failure."""
    if isinstance(exc, httpx.TimeoutException):
        return "timeout"
    if isinstance(exc, httpx.HTTPStatusError):
        return f"HTTP {exc.response.status_code}"
    if isinstance(exc, httpx.HTTPError):
        return "network error"
    return type(exc).__name__


class _BaseHTTPProvider(LLMProvider):
    """Shared plumbing: one POST, one timeout, telemetry, no leaked details."""

    name = "base"
    timeout = 30.0

    def _telemetry(self, started: float, model: str,
                   usage: dict[str, Any] | None = None) -> dict[str, Any]:
        usage = usage or {}
        return {
            "provider": self.name,
            "model": model,
            "latency_ms": round((time.perf_counter() - started) * 1000, 2),
            "input_tokens": usage.get("input_tokens") or usage.get("prompt_tokens"),
            "output_tokens": usage.get("output_tokens") or usage.get("completion_tokens"),
            "estimated_cost_usd": None,
        }


@dataclass
class MiniMaxProvider(_BaseHTTPProvider):
    """MiniMax over the OpenAI-compatible chat/completions API."""

    base_url: str
    api_key: str
    model: str
    name: str = PROVIDER_MINIMAX
    max_tokens: int = MAX_TOKENS
    timeout: float = LLM_TIMEOUT

    async def summarize(self, prompt: str, slot: Callable[[], bool] | None = None) -> str:
        started = time.perf_counter()
        try:
            async with httpx.AsyncClient(timeout=self.timeout) as client:
                response = await client.post(
                    f"{self.base_url.rstrip('/')}/chat/completions",
                    headers={"Authorization": f"Bearer {self.api_key}"},
                    json={
                        "model": self.model,
                        "messages": [{"role": "user", "content": prompt}],
                        "temperature": 0,
                        "max_tokens": self.max_tokens,
                    },
                )
                response.raise_for_status()
                data = response.json()
        except Exception as exc:
            raise LLMUnavailable(self.name, _safe_reason(exc)) from exc

        try:
            content = data["choices"][0]["message"]["content"]
        except (KeyError, IndexError, TypeError) as exc:
            # The model writes its reasoning first and the answer after. If the
            # token budget runs out during the reasoning, the answer is never
            # written and the message carries no content at all. That is not
            # a broken response shape - the provider ran out of budget.
            raise LLMUnavailable(self.name, _reason_of(data)) from exc

        self.last_telemetry = self._telemetry(
            started, data.get("model") or self.model, data.get("usage"))
        return content


@dataclass
class OpenCodeGoProvider(_BaseHTTPProvider):
    """OpenCode Go, speaking whichever API the chosen model actually serves.

    `minimax-m3` is served over the Anthropic-style /messages endpoint, the
    flash model over the OpenAI-style /chat/completions endpoint. The
    transport is resolved from the model id, and falls back to
    chat-completions for an unknown id.
    """

    api_key: str
    model: str
    base_url: str = ""
    transport: str = ""
    name: str = PROVIDER_OPENCODE_GO
    max_tokens: int = MAX_TOKENS
    timeout: float = LLM_TIMEOUT

    def __post_init__(self) -> None:
        if not self.transport:
            self.transport = OPENCODE_GO_MODEL_TRANSPORT.get(self.model, "chat-completions")
        if not self.base_url:
            base = (
                OPENCODE_GO_ANTHROPIC_BASE_URL
                if self.transport == "messages"
                else OPENCODE_GO_OPENAI_BASE_URL
            )
            self.base_url = base

    def _headers(self) -> dict[str, str]:
        headers = {"x-opencode-session": f"fsf-{uuid.uuid4().hex[:16]}"}
        if self.transport == "messages":
            headers["x-api-key"] = self.api_key
            headers["anthropic-version"] = "2023-06-01"
        else:
            headers["Authorization"] = f"Bearer {self.api_key}"
        return headers

    def _payload(self, prompt: str) -> dict[str, Any]:
        if self.transport == "messages":
            return {
                "model": self.model,
                "max_tokens": self.max_tokens,
                "messages": [{"role": "user", "content": prompt}],
            }
        return {
            "model": self.model,
            "messages": [{"role": "user", "content": prompt}],
            "temperature": 0,
            "max_tokens": self.max_tokens,
        }

    def _extract(self, data: dict[str, Any]) -> str:
        if self.transport == "messages":
            blocks = data.get("content") or []
            text = "".join(
                block.get("text", "")
                for block in blocks
                if isinstance(block, dict) and block.get("type") == "text"
            )
            if not text:
                raise LLMUnavailable(self.name, "unexpected response shape")
            return text
        try:
            return data["choices"][0]["message"]["content"]
        except (KeyError, IndexError, TypeError) as exc:
            raise LLMUnavailable(self.name, "unexpected response shape") from exc

    async def summarize(self, prompt: str, slot: Callable[[], bool] | None = None) -> str:
        started = time.perf_counter()
        endpoint = (
            f"{self.base_url.rstrip('/')}/messages"
            if self.transport == "messages"
            else f"{self.base_url.rstrip('/')}/chat/completions"
        )
        try:
            async with httpx.AsyncClient(timeout=self.timeout) as client:
                response = await client.post(
                    endpoint,
                    headers=self._headers(),
                    json=self._payload(prompt),
                )
                response.raise_for_status()
                data = response.json()
        except Exception as exc:
            raise LLMUnavailable(self.name, _safe_reason(exc)) from exc

        text = self._extract(data)
        self.last_telemetry = self._telemetry(
            started, data.get("model") or self.model, data.get("usage"))
        return text


@dataclass
class FallbackLLMProvider(LLMProvider):
    """Tries providers in order; the first success wins.

    On total failure the last error is raised as `LLMUnavailable`, so the
    caller can answer 503 instead of leaking a raw provider exception.

    Every provider attempt takes a slot from the LLM budget: each attempt is
    a real request to a paid provider, so each one is counted - including the
    attempts that fail and the ones made after the primary provider gave up.
    The slot is taken before the call and never returned.
    """

    providers: list[LLMProvider] = field(default_factory=list)
    name: str = "fallback"

    async def summarize(self, prompt: str, slot: Callable[[], bool] | None = None) -> str:
        last: Exception | None = None
        for provider in self.providers:
            if slot is not None and not slot():
                # The LLM budget is exhausted. Stop before spending anything
                # on the provider - no request was sent, so no quota is used.
                last = LLMUnavailable(provider.name, "budget exhausted")
                break
            try:
                text = await provider.summarize(prompt)
            except Exception as exc:
                # Every provider's own summarize() already turns its
                # failure into an LLMUnavailable(provider, reason) before
                # it gets here (see MiniMaxProvider above) - .reason is
                # built to be log-safe, never a URL/key/response body. Log
                # each attempt as it happens: before this, only the LAST
                # provider's failure was ever visible anywhere, so MiniMax
                # failing silently before OpenCode Go's 429 left no trace
                # of *why* MiniMax was skipped (@security found this
                # during the live run on 2026-12-03).
                reason = getattr(exc, "reason", None) or type(exc).__name__
                log.warning("%s failed: %s", provider.name, reason)
                last = exc
                continue
            self.last_telemetry = dict(provider.last_telemetry)
            self.last_telemetry["provider"] = provider.name
            return text

        if isinstance(last, LLMUnavailable):
            raise last
        raise LLMUnavailable("chain", "no provider available")


def build_minimax_provider() -> MiniMaxProvider | None:
    """MiniMax, when it is fully configured."""
    base_url = os.getenv("MINIMAX_BASE_URL", DEFAULT_MINIMAX_BASE_URL).strip()
    api_key = os.getenv("MINIMAX_API_KEY", "").strip()
    model = os.getenv("MINIMAX_MODEL", "").strip()
    if not (base_url and api_key and model):
        return None
    return MiniMaxProvider(base_url=base_url, api_key=api_key, model=model)


def build_opencode_go_provider() -> OpenCodeGoProvider | None:
    """OpenCode Go, when a key is present.

    The model id may be pinned in OPENCODE_GO_MODEL. When it is not, the id is
    taken from MINIMAX_MODEL when that model is served by OpenCode Go, and
    otherwise the flash model is used - it is the cheaper one and the one that
    matches the job (short business comparison).
    """
    api_key = os.getenv("OPENCODE_GO_API_KEY", "").strip()
    if not api_key:
        return None

    model = os.getenv("OPENCODE_GO_MODEL", "").strip()
    if not model:
        model = os.getenv("MINIMAX_MODEL", "").strip()
    if model not in OPENCODE_GO_MODEL_TRANSPORT:
        model = "minimax-m3.1-flash"
    return OpenCodeGoProvider(api_key=api_key, model=model)


def build_provider_chain() -> LLMProvider:
    """Build the runtime chain.

    `LLM_PROVIDER` picks the order:
      * `auto` (default) - MiniMax first, OpenCode Go second;
      * `opencode_go`     - OpenCode Go first, MiniMax second;
      * `minimax`         - MiniMax only;
      * `mock`            - the deterministic provider, for offline work.

    The mock provider is never part of the live chain: it would silently
    replace a real comparison with a canned sentence. `mock` is selected
    explicitly instead.
    """
    mode = os.getenv("LLM_PROVIDER", "auto").strip().lower()

    if mode == "mock":
        return MockLLMProvider()

    minimax = build_minimax_provider()
    opencode = build_opencode_go_provider()

    chain: list[LLMProvider] = []
    if mode == "minimax":
        if minimax:
            chain.append(minimax)
    elif mode == "opencode_go":
        if opencode:
            chain.append(opencode)
        if minimax:
            chain.append(minimax)
    else:
        if minimax:
            chain.append(minimax)
        if opencode:
            chain.append(opencode)

    if not chain:
        # Nothing is configured: fall back to the mock so the app still starts
        # and says so honestly in the telemetry.
        return MockLLMProvider()
    return FallbackLLMProvider(providers=chain)


async def resolve_models(api_key: str, base_url: str = DEFAULT_MINIMAX_BASE_URL) -> list[str]:
    """Fetch the real model IDs from a provider. Never hardcode them."""
    async with httpx.AsyncClient(timeout=15) as client:
        response = await client.get(
            f"{base_url.rstrip('/')}/models",
            headers={"Authorization": f"Bearer {api_key}"},
        )
        response.raise_for_status()
        data = response.json()
    return [item.get("id") for item in data.get("data", []) if item.get("id")]


async def resolve_opencode_go_models(api_key: str) -> list[dict[str, Any]]:
    """Model ids and the API each one speaks, straight from OpenCode Go."""
    async with httpx.AsyncClient(timeout=15) as client:
        response = await client.get(
            OPENCODE_GO_MODELS_URL,
            headers={"Authorization": f"Bearer {api_key}"},
        )
        response.raise_for_status()
        data = response.json()
    models = []
    for item in data.get("data", []):
        if not item.get("id"):
            continue
        models.append({
            "id": item["id"],
            "recommended_api": item.get("recommended_api"),
            "base_url": _api_base_url(item),
        })
    return models


def _api_base_url(model: dict[str, Any]) -> str:
    """The base URL the model is actually served on."""
    api = model.get("api") or {}
    for entry in api.values():
        if isinstance(entry, dict) and entry.get("base_url"):
            return entry["base_url"]
    return ""


__all__ = [
    "LLMProvider", "MockLLMProvider", "LLMUnavailable",
    "MiniMaxProvider", "OpenCodeGoProvider", "FallbackLLMProvider",
    "build_provider_chain", "build_minimax_provider", "build_opencode_go_provider",
    "resolve_models", "resolve_opencode_go_models",
    "PROVIDER_MINIMAX", "PROVIDER_OPENCODE_GO", "PROVIDER_MOCK",
]
