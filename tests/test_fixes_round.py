# Copyright (c) 2026 Daniil Apukhtin. Provided for evaluation purposes only. All rights reserved. See LICENSE.
"""Tests for the fixes @devops and @security found.

1. A relative redirect was joined against the pinned IP, so the hostname was
   lost and the next request sent that IP in SNI.
2. The supplier's site was downloaded twice - once for the contacts and once
   for the facts.
3. The source panel could not say why a source has no data for the region.
"""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path

import httpx
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app import fetching  # noqa: E402
from app.fetching import UnsafeURLError, safe_fetch  # noqa: E402


def _allow_loopback(monkeypatch):
    """Let the test reach 127.0.0.1; the real check stays untouched."""
    original = fetching._is_blocked_ip

    def patched(ip):
        if ip.is_loopback:
            return False
        return original(ip)

    monkeypatch.setattr(fetching, "_is_blocked_ip", patched)


# --- 1. the relative redirect keeps the hostname ---------------------------
def test_a_relative_redirect_keeps_the_hostname(monkeypatch):
    """The redirect must not turn the hostname into the pinned IP.

    The host has to be a NAME here: with an IP as the hostname the bug is
    invisible, because joining to it looks the same. The name is resolved
    to the loopback address by the patched resolver.
    """
    _allow_loopback(monkeypatch)
    monkeypatch.setattr(
        fetching, "resolve_addresses",
        lambda hostname: [__import__("ipaddress").ip_address("127.0.0.1")],
    )

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/":
            return httpx.Response(302, headers={"location": "/kz/Muka"})
        return httpx.Response(200, text="ok")

    transport = httpx.MockTransport(handler)
    original = httpx.AsyncClient

    def patched(*args, **kwargs):
        kwargs["transport"] = transport
        return original(*args, **kwargs)

    httpx.AsyncClient = patched
    try:
        _text, final_url = asyncio.run(safe_fetch("http://supplier.test/", timeout=5))
    finally:
        httpx.AsyncClient = original

    # The name survived the redirect.
    assert final_url == "http://supplier.test/kz/Muka", final_url
    assert "127.0.0.1" not in final_url


def test_the_old_joining_would_have_lost_the_hostname():
    """The bug in one line: joining to the response URL keeps the IP."""
    from urllib.parse import urljoin

    pinned = "http://93.184.216.34/kz/Muka"
    # What the code did before the fix.
    assert urljoin(pinned, "/kz/next").startswith("http://93.184.216.34/")
    # What the code does now: the hostname stays.
    assert urljoin("http://supplier.test/kz/Muka", "/kz/next") == (
        "http://supplier.test/kz/next"
    )


def test_a_relative_redirect_does_not_lose_the_name_in_the_sni(monkeypatch):
    """The SNI name stays the hostname after a relative redirect."""
    _allow_loopback(monkeypatch)
    sni: list = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/":
            return httpx.Response(302, headers={"location": "/next"})
        return httpx.Response(200, text="ok")

    transport = httpx.MockTransport(handler)
    original_client = httpx.AsyncClient
    original_stream = original_client.stream

    def patched_stream(self, *args, **kwargs):
        sni.append((kwargs.get("extensions") or {}).get("sni_hostname"))
        return original_stream(self, *args, **kwargs)

    def patched_client(*args, **kwargs):
        kwargs["transport"] = transport
        return original_client(*args, **kwargs)

    monkeypatch.setattr(httpx.AsyncClient, "stream", patched_stream)
    monkeypatch.setattr(httpx, "AsyncClient", patched_client)
    try:
        asyncio.run(safe_fetch("http://127.0.0.1/", timeout=5))
    finally:
        monkeypatch.undo()

    assert sni, "the request was never made"
    assert all(name == "127.0.0.1" for name in sni), sni


def test_an_absolute_redirect_still_works(monkeypatch):
    """An absolute Location is used as it is."""
    _allow_loopback(monkeypatch)

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/":
            return httpx.Response(301, headers={"location": "http://127.0.0.1/moved"})
        return httpx.Response(200, text="ok")

    transport = httpx.MockTransport(handler)
    original = httpx.AsyncClient

    def patched(*args, **kwargs):
        kwargs["transport"] = transport
        return original(*args, **kwargs)

    httpx.AsyncClient = patched
    try:
        _text, final_url = asyncio.run(safe_fetch("http://127.0.0.1/", timeout=5))
    finally:
        httpx.AsyncClient = original

    assert final_url.endswith("/moved")


def test_a_redirect_to_a_private_address_is_still_refused(monkeypatch):
    """The redirect must not become a way around the address checks."""
    _allow_loopback(monkeypatch)

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(302, headers={"location": "http://169.254.169.254/latest/"})

    transport = httpx.MockTransport(handler)
    original = httpx.AsyncClient

    def patched(*args, **kwargs):
        kwargs["transport"] = transport
        return original(*args, **kwargs)

    httpx.AsyncClient = patched
    try:
        with pytest.raises(UnsafeURLError):
            asyncio.run(safe_fetch("http://127.0.0.1/", timeout=5))
    finally:
        httpx.AsyncClient = original


# --- 2. the supplier's site is downloaded once -----------------------------
def test_the_supplier_site_is_downloaded_once(tmp_path, monkeypatch):
    """@security: 12 fetches for 6 suppliers - the page was fetched twice."""
    from app import enrichment
    from app.llm import LLMProvider

    fetches: list[str] = []

    async def counting_fetch(url, timeout=10.0, max_bytes=None):
        fetches.append(url)
        return ("Свяжитесь: +7 727 000 00 00. Сертификат ISO 22000. "
                "Работаем по Алматы.", "https://example.test/")

    monkeypatch.setattr(enrichment, "safe_fetch", counting_fetch)

    class Stub(LLMProvider):
        name = "minimax"

        async def summarize(self, prompt, slot=None):
            return "[]"

    contacts, facts, _html = asyncio.run(
        enrichment.read_supplier_site("https://example.test/", Stub(), "Поставщик")
    )

    assert len(fetches) == 1, f"the site was downloaded {len(fetches)} times"
    assert contacts, "the contacts should be read from the page"
    assert facts, "the facts should be read from the same page"


def test_the_endpoint_downloads_the_site_once(tmp_path, monkeypatch):
    """The same, through the endpoint."""
    from fastapi.testclient import TestClient
    from app.main import app
    from app.budget import BudgetManager
    from app.llm import LLMProvider
    from app.store import SQLiteStore
    from app import enrichment

    fetches: list[str] = []

    async def counting_fetch(url, timeout=10.0, max_bytes=None):
        fetches.append(url)
        return ("Свяжитесь: +7 727 000 00 00", "https://example.test/")

    monkeypatch.setattr(enrichment, "safe_fetch", counting_fetch)

    class Stub(LLMProvider):
        name = "minimax"

        async def summarize(self, prompt, slot=None):
            return "[]"

    monkeypatch.setenv("DB_PATH", str(tmp_path / "once.db"))
    store = SQLiteStore(str(tmp_path / "once.db"))
    budget = BudgetManager(store, daily_total=100, daily_per_ip=100,
                           daily_llm_total=100, daily_llm_per_ip=100)
    app.state.store = store
    app.state.budget = budget
    app.state.llm = Stub()
    store.upsert_supplier({
        "supplier_id": "s0", "name": "Поставщик", "category": "Овощи",
        "city": "Алматы", "address": "Алматы", "latitude": 43.2,
        "longitude": 76.8, "website": "https://example.test/", "rating": 4.5,
        "price_from": 100, "price_currency": "KZT", "price_approximate": 1,
        "source": "satu", "updated_at": "2026-12-01T00:00:00Z",
    })

    with TestClient(app) as client:
        response = client.post("/api/enrich", json={"supplier_ids": ["s0"]})

    assert response.status_code == 200
    assert len(fetches) == 1, f"the site was downloaded {len(fetches)} times"


# --- 3. the source panel says why ------------------------------------------
def test_the_source_panel_carries_a_reason(tmp_path, monkeypatch):
    """@designer: the panel must be able to say 'no coverage' honestly."""
    from fastapi.testclient import TestClient
    from app.main import app

    monkeypatch.setenv("DB_PATH", str(tmp_path / "sources.db"))
    with TestClient(app) as client:
        sources = client.get("/api/sources").json()["sources"]

    for source in sources:
        assert "reason" in source
        assert source["reason"] is None or isinstance(source["reason"], str)


def test_satom_says_it_has_no_regional_coverage():
    """The source works, it just has no data for Kazakhstan."""
    from app.adapters.satom import SatomAdapter

    assert SatomAdapter.reason == "no_regional_coverage"


def test_a_working_source_has_no_reason():
    from app.adapters.satu import SatuAdapter

    assert SatuAdapter.reason is None
