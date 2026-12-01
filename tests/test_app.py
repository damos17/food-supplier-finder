"""Test suite: limits, degraded mode, owner bypass, cache, data honesty."""

from __future__ import annotations

import asyncio
import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.adapters.base import AdapterRegistry, SourceAdapter, SupplierRecord  # noqa: E402
from app.adapters.twogis import TwoGisAdapter  # noqa: E402
from app.budget import BudgetManager  # noqa: E402
from app.fetching import UnsafeURLError, apply_crawl_rules, validate_url  # noqa: E402
from app.geo import resolve_city  # noqa: E402
from app.logging_utils import mask_secrets  # noqa: E402
from app.search import SearchService  # noqa: E402
from app.store import SQLiteStore  # noqa: E402


@pytest.fixture()
def store(tmp_path) -> SQLiteStore:
    return SQLiteStore(str(tmp_path / "test.db"))


@pytest.fixture()
def budget(store) -> BudgetManager:
    return BudgetManager(store, daily_total=5, daily_per_ip=2)


@pytest.fixture()
def registry() -> AdapterRegistry:
    registry = AdapterRegistry()
    registry.register(TwoGisAdapter())
    return registry


@pytest.fixture()
def service(store, budget, registry) -> SearchService:
    return SearchService(store, budget, registry, cache_ttl=3600)


# --- limits ---------------------------------------------------------------
def test_per_ip_limit_blocks_second_live_search(store, budget, registry):
    manager = BudgetManager(store, daily_total=5, daily_per_ip=2)
    assert manager.check("1.2.3.4").allowed
    manager.consume("1.2.3.4")
    decision = manager.check("1.2.3.4")
    assert decision.allowed is True  # second one still fits
    manager.consume("1.2.3.4")
    decision = manager.check("1.2.3.4")
    assert decision.allowed is False
    assert "this IP" in decision.reason


def test_total_limit_blocks_across_ips(store):
    manager = BudgetManager(store, daily_total=5, daily_per_ip=2)
    for index in range(5):
        ip = f"10.0.0.{index}"
        assert manager.check(ip).allowed
        manager.consume(ip)
    decision = manager.check("10.0.0.99")
    assert decision.allowed is False
    assert "all users" in decision.reason


def test_owner_token_bypasses_limits(store, monkeypatch):
    monkeypatch.setenv("OWNER_TOKEN", "owner-secret")
    manager = BudgetManager(store, daily_total=5, daily_per_ip=2)
    for _ in range(20):
        manager.consume("9.9.9.9")
    decision = manager.check("9.9.9.9", owner_token="owner-secret")
    assert decision.allowed is True
    assert decision.bypassed is True


def test_wrong_owner_token_does_not_bypass(store, monkeypatch):
    monkeypatch.setenv("OWNER_TOKEN", "owner-secret")
    manager = BudgetManager(store, daily_total=5, daily_per_ip=2)
    decision = manager.check("9.9.9.9", owner_token="wrong")
    assert decision.bypassed is False


# --- search behaviour -----------------------------------------------------
def test_first_search_live_then_cache_hit(service, store):
    outcome = asyncio.run(service.search("продукт", "Москва", "1.1.1.1"))
    assert outcome.degraded is False
    assert outcome.from_cache is False
    assert len(outcome.suppliers) > 0

    cached = asyncio.run(service.search("продукт", "Москва", "1.1.1.1"))
    assert cached.from_cache is True
    assert cached.degraded is False


def test_cache_is_unlimited_by_budget(service, budget, store):
    # Seed the cache while the budget is still available.
    seeded = asyncio.run(service.search("продукт", "Москва", "1.1.1.1"))
    assert seeded.from_cache is False
    assert len(seeded.suppliers) > 0

    # Now exhaust the budget completely.
    budget.reset()
    for index in range(5):
        budget.consume(f"3.3.3.{index}")

    cached = asyncio.run(service.search("продукт", "Москва", "1.1.1.1"))
    assert cached.from_cache is True
    assert cached.degraded is False
    assert len(cached.suppliers) > 0


def test_limit_exhausted_returns_degraded_not_500(service, budget, store):
    for index in range(5):
        budget.consume(f"4.4.4.{index}")
    outcome = asyncio.run(service.search("овощи", "Москва", "1.1.1.1"))
    assert outcome.degraded is True
    assert "Лимит живых поисков исчерпан" in outcome.reason
    assert outcome.suppliers == []


def test_unknown_city_degrades_without_inventing_coordinates(service):
    outcome = asyncio.run(service.search("овощи", "НеизвестныйГород", "1.1.1.1"))
    assert outcome.degraded is True
    assert "не найден" in outcome.reason


def test_upstream_failure_degrades_gracefully(store, budget):
    class BrokenAdapter(SourceAdapter):
        name = "broken"

        def available(self) -> bool:
            return True

        def search(self, query, city=None, limit=20):
            raise RuntimeError("upstream is down")

    registry = AdapterRegistry()
    registry.register(BrokenAdapter())
    service = SearchService(store, budget, registry, default_source="broken")
    outcome = asyncio.run(service.search("овощи", "Москва", "1.1.1.1"))
    assert outcome.degraded is True
    assert "Источник недоступен" in outcome.reason


# --- data honesty ---------------------------------------------------------
def test_missing_fields_stay_none(service):
    outcome = asyncio.run(service.search("склад", "Москва", "1.1.1.1"))
    supplier = next(s for s in outcome.suppliers if s.name == "Холодный склад «Мороз»")
    assert supplier.price_from is None
    assert supplier.rating is None
    row = supplier.to_row()
    assert row["price_from"] is None
    assert row["price_approximate"] == 1


def test_contact_groups_never_populated(service):
    outcome = asyncio.run(service.search("продукт", "Москва", "1.1.1.1"))
    for supplier in outcome.suppliers:
        assert supplier.contact_groups is None


def test_paid_field_never_requested():
    from app.adapters.twogis import TwoGisLiveAdapter
    adapter = TwoGisLiveAdapter(api_key="x")
    fields = adapter._request_fields()
    assert not any("contact_groups" in field for field in fields)


# --- geo ------------------------------------------------------------------
def test_city_resolves_to_coordinates():
    city = resolve_city("мск")
    assert city is not None
    assert city.latitude > 0 and city.longitude > 0


def test_unknown_city_returns_none():
    assert resolve_city("Калмыкия-Заповедная") is None


# --- security -------------------------------------------------------------
def test_ssrf_blocks_private_and_loopback():
    for url in ["http://127.0.0.1/x", "http://localhost/x", "http://10.0.0.1/x",
                "http://192.168.1.1/x", "http://169.254.169.254/latest/meta-data/"]:
        with pytest.raises(UnsafeURLError):
            validate_url(url)


def test_ssrf_blocks_non_http_schemes():
    for url in ["file:///etc/passwd", "ftp://example.com/x", "gopher://example.com"]:
        with pytest.raises(UnsafeURLError):
            validate_url(url)


def test_ssrf_blocks_credentials_in_url():
    with pytest.raises(UnsafeURLError):
        validate_url("http://user:pass@example.com/")


def test_crawl_rules_block_query_and_search_paths():
    with pytest.raises(UnsafeURLError):
        apply_crawl_rules("https://satom.ru/catalog/?q=1", [])
    with pytest.raises(UnsafeURLError):
        apply_crawl_rules("https://satom.ru/search/ovoshchi", [])
    with pytest.raises(UnsafeURLError):
        apply_crawl_rules("https://satom.ru/poisk/ovoshchi", [])
    assert apply_crawl_rules("https://satom.ru/catalog/ovoshchi", []) == \
        "https://satom.ru/catalog/ovoshchi"


def test_key_is_masked_in_logs():
    masked = mask_secrets("GET https://catalog.api.2gis.com/3.0/items?key=SUPERSECRET123&text=abc")
    assert "SUPERSECRET123" not in masked
    assert "REDACTED" in masked


def test_bearer_token_is_masked():
    masked = mask_secrets("Authorization: Bearer abcdefghijklmnopqrstuvwxyz")
    assert "abcdefghijklmnopqrstuvwxyz" not in masked


# --- client IP trust ------------------------------------------------------
def _request(peer: str, xff: str | None):
    from starlette.requests import Request
    headers = [(b"x-forwarded-for", xff.encode())] if xff else []
    scope = {
        "type": "http", "client": (peer, 1234), "headers": headers,
        "method": "GET", "path": "/", "query_string": b"", "scheme": "http",
        "server": ("test", 80),
    }
    return Request(scope)


def test_xff_honoured_only_from_trusted_proxy(monkeypatch):
    from app.main import client_ip
    monkeypatch.setenv("TRUSTED_PROXIES", "127.0.0.1")

    # Trusted peer (Caddy): the left-most XFF entry is the real client.
    assert client_ip(_request("127.0.0.1", "1.2.3.4, 5.6.7.8")) == "1.2.3.4"

    # Untrusted peer: XFF is ignored, the socket address is used. A direct
    # client must not be able to spoof its IP to escape the per-IP limit.
    assert client_ip(_request("203.0.113.9", "1.2.3.4")) == "203.0.113.9"

    # Trusted peer without XFF falls back to the peer address.
    assert client_ip(_request("127.0.0.1", None)) == "127.0.0.1"


# --- API surface ----------------------------------------------------------
def test_malformed_body_returns_422_not_500():
    """A non-UTF-8 or broken JSON body is a client error, never a 500."""
    from fastapi.testclient import TestClient
    from app.main import app

    with TestClient(app) as client:
        # CP1251 bytes for "Привет" - not valid UTF-8.
        response = client.post(
            "/api/suppliers/2gis:1/notes",
            content=b'{"body": "\xcf\xf0\xe8\xe2\xe5\xf2"}',
            headers={"content-type": "application/json"},
        )
        assert response.status_code == 422

        response = client.post(
            "/api/suppliers/2gis:1/notes",
            content=b"{not json",
            headers={"content-type": "application/json"},
        )
        assert response.status_code == 422

        # A valid JSON array (not an object) is also rejected cleanly.
        response = client.post(
            "/api/suppliers/2gis:1/notes",
            content=b"[1,2,3]",
            headers={"content-type": "application/json"},
        )
        assert response.status_code == 422
