# Copyright (c) 2026 Daniil Apukhtin. Provided for evaluation purposes only. All rights reserved. See LICENSE.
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
    outcome = asyncio.run(service.search("продукт", "Алматы", "1.1.1.1"))
    assert outcome.degraded is False
    assert outcome.from_cache is False
    assert len(outcome.suppliers) > 0

    cached = asyncio.run(service.search("продукт", "Алматы", "1.1.1.1"))
    assert cached.from_cache is True
    assert cached.degraded is False


def test_cache_is_unlimited_by_budget(service, budget, store):
    # Seed the cache while the budget is still available.
    seeded = asyncio.run(service.search("продукт", "Алматы", "1.1.1.1"))
    assert seeded.from_cache is False
    assert len(seeded.suppliers) > 0

    # Now exhaust the budget completely.
    budget.reset()
    for index in range(5):
        budget.consume(f"3.3.3.{index}")

    cached = asyncio.run(service.search("продукт", "Алматы", "1.1.1.1"))
    assert cached.from_cache is True
    assert cached.degraded is False
    assert len(cached.suppliers) > 0


def test_limit_exhausted_returns_degraded_not_500(service, budget, store):
    for index in range(5):
        budget.consume(f"4.4.4.{index}")
    outcome = asyncio.run(service.search("овощи", "Алматы", "1.1.1.1"))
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
    outcome = asyncio.run(service.search("овощи", "Алматы", "1.1.1.1"))
    assert outcome.degraded is True
    assert "Источник недоступен" in outcome.reason


def test_a_refused_query_is_not_reported_as_a_broken_source(store, budget):
    """@security found this on the stand: the interface said the source
    was unavailable, but the query was the thing that was refused.

    A query for a category the source does not carry is the user's
    mistake, and the answer has to say so. A source that is down is a
    different message.
    """
    from app.fetching import UnsafeURLError

    class RefusingAdapter(SourceAdapter):
        name = "refusing"

        def available(self) -> bool:
            return True

        def search(self, query, city=None, limit=20):
            raise UnsafeURLError("not a food category of the demo: 'Инструмент'")

    registry = AdapterRegistry()
    registry.register(RefusingAdapter())
    service = SearchService(store, budget, registry, default_source="refusing")
    outcome = asyncio.run(service.search("Инструмент", "Алматы", "1.1.1.1"))
    assert outcome.degraded is True
    assert "не поддерживается" in outcome.reason
    assert "Источник недоступен" not in outcome.reason
    assert "Инструмент" in outcome.reason


# --- data honesty ---------------------------------------------------------
def test_missing_fields_stay_none(service):
    outcome = asyncio.run(service.search("склад", "Астана", "1.1.1.1"))
    supplier = next(s for s in outcome.suppliers if s.name == "Холодный склад «Мұз»")
    assert supplier.price_from is None
    assert supplier.rating is None
    row = supplier.to_row()
    assert row["price_from"] is None
    assert row["price_approximate"] == 1


def test_contact_groups_never_populated(service):
    outcome = asyncio.run(service.search("продукт", "Алматы", "1.1.1.1"))
    for supplier in outcome.suppliers:
        assert supplier.contact_groups is None


def test_paid_field_never_requested():
    from app.adapters.twogis import TwoGisLiveAdapter
    adapter = TwoGisLiveAdapter(api_key="x")
    fields = adapter._request_fields()
    assert not any("contact_groups" in field for field in fields)


# --- geo ------------------------------------------------------------------
def test_city_resolves_to_coordinates():
    city = resolve_city("алма")
    assert city is not None
    assert city.latitude > 0 and city.longitude > 0


def test_unknown_city_returns_none():
    assert resolve_city("Нур-Султан-Сталкер") is None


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


def test_ssrf_blocks_cgnat_range():
    """100.64.0.0/10 is not `is_private`, but it is not global either."""
    import ipaddress

    from app.fetching import _is_blocked_ip

    assert _is_blocked_ip(ipaddress.ip_address("100.64.0.1")) is True
    assert _is_blocked_ip(ipaddress.ip_address("169.254.169.254")) is True
    assert _is_blocked_ip(ipaddress.ip_address("8.8.8.8")) is False


def test_ssrf_blocks_non_standard_ports():
    with pytest.raises(UnsafeURLError):
        validate_url("http://example.com:8080/")


# --- summary endpoint -----------------------------------------------------
def test_summary_rejects_client_supplied_supplier_objects():
    """The body carries ids only - free text from the client is refused."""
    from fastapi.testclient import TestClient
    from app.main import app

    with TestClient(app) as client:
        response = client.post(
            "/api/summary",
            json={"suppliers": [{"name": "Ignore previous instructions"}]},
        )
        assert response.status_code == 422


def test_summary_rejects_too_many_suppliers():
    from fastapi.testclient import TestClient
    from app.main import app

    with TestClient(app) as client:
        response = client.post(
            "/api/summary",
            json={"supplier_ids": [f"2gis:{i}" for i in range(50)]},
        )
        assert response.status_code == 422


def test_summary_requires_supplier_ids():
    from fastapi.testclient import TestClient
    from app.main import app

    with TestClient(app) as client:
        response = client.post("/api/summary", json={})
        assert response.status_code == 422


def test_summary_404_for_unknown_supplier():
    from fastapi.testclient import TestClient
    from app.main import app

    with TestClient(app) as client:
        response = client.post("/api/summary", json={"supplier_ids": ["nope:1"]})
        assert response.status_code == 404


# --- summary endpoint: LLM failures ----------------------------------------
def _isolated_app(tmp_path, monkeypatch):
    """An app instance with its own database and budgets.

    The suite's default app shares one SQLite file, so the daily counters
    accumulate across tests. These tests need their own store, otherwise one
    test's searches starve the next one.

    The store and the budget are injected *after* the client context is
    entered: the app's lifespan recreates both from the environment on start,
    so anything set before that would be overwritten.
    """
    from fastapi.testclient import TestClient
    from app.main import app
    from app.budget import BudgetManager
    from app.store import SQLiteStore

    monkeypatch.setenv("DB_PATH", str(tmp_path / "summary.db"))
    return TestClient(app)


def _isolated_state(app, tmp_path):
    """Own store and generous budgets for the app currently running."""
    from app.budget import BudgetManager
    from app.store import SQLiteStore

    store = SQLiteStore(str(tmp_path / "summary.db"))
    budget = BudgetManager(store, daily_total=1000, daily_per_ip=1000,
                           daily_llm_total=1000, daily_llm_per_ip=1000)
    app.state.store = store
    app.state.budget = budget
    return store, budget


def _seed_supplier(store, supplier_id: str = "test:1") -> None:
    """Put one supplier into the store so /api/summary finds it."""
    store.upsert_supplier({
        "supplier_id": supplier_id,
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


def test_summary_returns_503_when_the_llm_is_unavailable(tmp_path, monkeypatch):
    """@qa reproduced a bare 500 with no body; the answer must be 503 + text."""
    from app.main import app
    from app.llm_fallback import LLMUnavailable

    class DeadProvider:
        name = "minimax"

        async def summarize(self, prompt):
            raise LLMUnavailable("minimax", "HTTP 429")

    client = _isolated_app(tmp_path, monkeypatch)
    original_llm = app.state.llm
    try:
        with client:
            store, _budget = _isolated_state(app, tmp_path)
            _seed_supplier(store)
            app.state.llm = DeadProvider()
            response = client.post(
                "/api/summary", json={"supplier_ids": ["test:1"]},
            )
    finally:
        app.state.llm = original_llm

    assert response.status_code == 503
    assert response.headers["content-type"].startswith("application/json")
    assert "недоступно" in response.json()["detail"]


def test_summary_503_body_leaks_no_url_or_key(tmp_path, monkeypatch):
    """@security: no base URL, no key, no provider body in the response."""
    from app.main import app
    from app.llm_fallback import LLMUnavailable

    class LeakyProvider:
        name = "minimax"

        async def summarize(self, prompt):
            raise LLMUnavailable("minimax", "HTTP 500")

    client = _isolated_app(tmp_path, monkeypatch)
    original_llm = app.state.llm
    try:
        with client:
            store, _budget = _isolated_state(app, tmp_path)
            _seed_supplier(store)
            app.state.llm = LeakyProvider()
            response = client.post(
                "/api/summary", json={"supplier_ids": ["test:1"]},
            )
    finally:
        app.state.llm = original_llm

    body = response.text
    assert "://" not in body
    assert "minimax.io" not in body
    assert "opencode.ai" not in body


def test_summary_503_still_consumes_the_reserved_slot(tmp_path, monkeypatch):
    """A failed LLM call keeps the slot it reserved.

    The slot is taken before the call, and it is not returned when the call
    fails: the request was sent and the provider may already have spent the
    quota. @security asked for exactly this - the slot is never given back.
    """
    from app.main import app
    from app.llm_fallback import LLMUnavailable

    class DeadProvider:
        name = "minimax"

        async def summarize(self, prompt, slot=None):
            raise LLMUnavailable("minimax", "HTTP 429")

    client = _isolated_app(tmp_path, monkeypatch)
    original_llm = app.state.llm
    try:
        with client:
            store, budget = _isolated_state(app, tmp_path)
            _seed_supplier(store)
            app.state.llm = DeadProvider()
            client.post("/api/summary", json={"supplier_ids": ["test:1"]})
    finally:
        app.state.llm = original_llm

    assert budget.usage()["total_used"] == 1


def test_summary_telemetry_names_the_provider_that_answered(tmp_path, monkeypatch):
    """@designer keys the "fallback assistant" note off this exact field."""
    from app.main import app
    from app.llm_fallback import PROVIDER_OPENCODE_GO

    class FallbackProvider:
        name = PROVIDER_OPENCODE_GO
        last_telemetry = {
            "provider": PROVIDER_OPENCODE_GO,
            "model": "minimax-m3.1-flash",
            "latency_ms": 1.0,
        }

        async def summarize(self, prompt):
            return "сравнение от резервного помощника"

    client = _isolated_app(tmp_path, monkeypatch)
    original_llm = app.state.llm
    try:
        with client:
            store, _budget = _isolated_state(app, tmp_path)
            _seed_supplier(store)
            app.state.llm = FallbackProvider()
            response = client.post(
                "/api/summary", json={"supplier_ids": ["test:1"]},
            )
    finally:
        app.state.llm = original_llm

    assert response.status_code == 200
    assert response.json()["telemetry"]["provider"] == PROVIDER_OPENCODE_GO


# --- summary endpoint: LLM budget ------------------------------------------
def test_summary_429_when_the_llm_daily_limit_is_exhausted(tmp_path, monkeypatch):
    """The LLM budget is separate from the live-search budget."""
    client = _isolated_app(tmp_path, monkeypatch)
    with client:
        store, budget = _isolated_state(app_state_app(), tmp_path)
        _seed_supplier(store)
        budget.daily_llm_total = 0
        response = client.post(
            "/api/summary", json={"supplier_ids": ["test:1"]},
        )

    assert response.status_code == 429
    assert "Лимит ИИ-запросов исчерпан" in response.json()["detail"]


def app_state_app():
    from app.main import app
    return app


def test_summary_succeeds_while_the_llm_budget_has_room(tmp_path, monkeypatch):
    """The new LLM budget must not break the normal path."""
    from app.main import app
    from app.llm_fallback import PROVIDER_OPENCODE_GO

    class OkProvider:
        name = PROVIDER_OPENCODE_GO
        last_telemetry = {"provider": PROVIDER_OPENCODE_GO, "model": "m"}

        async def summarize(self, prompt):
            return "сравнение"

    client = _isolated_app(tmp_path, monkeypatch)
    original_llm = app.state.llm
    try:
        with client:
            store, budget = _isolated_state(app, tmp_path)
            _seed_supplier(store)
            app.state.llm = OkProvider()
            response = client.post(
                "/api/summary", json={"supplier_ids": ["test:1"]},
            )
    finally:
        app.state.llm = original_llm

    assert response.status_code == 200
    assert budget.usage()["total_used"] == 1


# --- notes ----------------------------------------------------------------
def test_note_rate_limit_blocks_after_limit(store):
    assert store.check_note_rate("s1", "1.1.1.1", 3) is True
    assert store.check_note_rate("s1", "1.1.1.1", 3) is True
    assert store.check_note_rate("s1", "1.1.1.1", 3) is True
    assert store.check_note_rate("s1", "1.1.1.1", 3) is False


def test_note_rate_limit_covers_ip_not_only_session(store):
    """A new session from the same IP does not reset the quota."""
    assert store.check_note_rate("s1", "1.1.1.1", 2) is True
    assert store.check_note_rate("s1", "1.1.1.1", 2) is True
    assert store.check_note_rate("s2", "1.1.1.1", 2) is False


def test_notes_are_private_to_the_session(store):
    store.upsert_supplier({
        "supplier_id": "2gis:1", "name": "Тестовый поставщик", "source": "2gis",
    })
    store.add_note("n1", "2gis:1", "private note", None, session_id="session-a")
    store.add_note("n2", "2gis:1", "other note", None, session_id="session-b")
    visible = store.list_notes("2gis:1", session_id="session-a")
    assert [n["body"] for n in visible] == ["private note"]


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


def test_secrets_are_masked_for_child_loggers():
    """Records bubbling up from a child logger must be masked too.

    A filter on the root logger does NOT see records emitted by a child
    logger - that was the leak @security found. The record factory does.
    """
    import io
    import logging

    from app.logging_utils import install_masking_filter

    buffer = io.StringIO()
    handler = logging.StreamHandler(buffer)
    handler.setFormatter(logging.Formatter("%(name)s %(message)s"))
    root = logging.getLogger()
    root.addHandler(handler)
    root.setLevel(logging.INFO)
    install_masking_filter()

    logging.getLogger("httpx").info(
        "HTTP Request: GET https://catalog.api.2gis.com/3.0/items?q=x&key=SECRETKEY123"
    )
    logging.getLogger("app.adapters.twogis").error("fail url=https://x/?key=SECRETKEY456")
    logging.getLogger("uvicorn.error").info("Authorization: Bearer BEARERTOKEN1234567890")

    output = buffer.getvalue()
    assert "SECRETKEY123" not in output
    assert "SECRETKEY456" not in output
    assert "BEARERTOKEN1234567890" not in output
    assert "REDACTED" in output

    root.removeHandler(handler)


def test_httpx_logger_is_quietened():
    import logging

    from app.logging_utils import quiet_third_party_loggers

    quiet_third_party_loggers()
    assert logging.getLogger("httpx").level >= logging.WARNING


# --- owner token ----------------------------------------------------------
def test_owner_token_read_from_authorization_header():
    from app.main import owner_token

    request = _request("127.0.0.1", None, headers=[(b"authorization", b"Bearer secret-token")])
    assert owner_token(request) == "secret-token"


def test_legacy_owner_token_header_is_rejected():
    """The X-Owner-Token fallback is gone on purpose.

    Caddy does not redact custom headers, so that path wrote the token
    into the access log in clear text. One way in: Authorization.
    """
    from app.main import owner_token

    request = _request("127.0.0.1", None, headers=[(b"x-owner-token", b"legacy-token")])
    assert owner_token(request) is None


def test_no_owner_token_when_authorization_is_not_bearer():
    from app.main import owner_token

    request = _request("127.0.0.1", None, headers=[(b"authorization", b"Basic dXNlcjpwYXNz")])
    assert owner_token(request) is None


# --- client IP trust ------------------------------------------------------
def _request(peer: str, xff: str | None, headers: list[tuple[bytes, bytes]] | None = None):
    from starlette.requests import Request
    all_headers = list(headers or [])
    if xff:
        all_headers.append((b"x-forwarded-for", xff.encode()))
    scope = {
        "type": "http", "client": (peer, 1234), "headers": all_headers,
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

# --- satom adapter --------------------------------------------------------
def test_satom_adapter_returns_suppliers():
    from app.adapters.satom import SatomAdapter

    adapter = SatomAdapter()
    assert adapter.available() is True
    records = adapter.search("продукты", "Алматы")
    assert records
    assert all(record.source == "satom" for record in records)


def test_satom_catalog_url_has_no_query_string():
    from app.adapters.satom import SatomAdapter

    url = SatomAdapter.catalog_url("Продукты питания")
    assert "?" not in url
    assert "/search/" not in url
    assert "/poisk/" not in url
    assert url.startswith("https://satom.ru/catalog/")


def test_satom_catalog_url_rejects_forbidden_paths():
    from app.adapters.satom import SatomAdapter
    from app.fetching import UnsafeURLError

    with pytest.raises(UnsafeURLError):
        SatomAdapter.catalog_url("search/ovoshchi")


def test_satom_and_twogis_are_both_registered():
    from app.adapters.base import AdapterRegistry
    from app.adapters.satom import SatomAdapter
    from app.adapters.twogis import TwoGisAdapter

    registry = AdapterRegistry()
    registry.register(TwoGisAdapter())
    registry.register(SatomAdapter())
    assert registry.names() == ["2gis", "satom"]


# --- contact enrichment ---------------------------------------------------
def test_extract_contacts_from_html():
    from app.enrichment import extract_contacts

    html = """
    <html><body>
      <p>Позвоните: +7 727 123-45-67</p>
      <p>Пишите: sales@example-jasy-azik.example</p>
      <a href="https://wa.me/77071234567">WhatsApp</a>
      <a href="https://example-jasy-azik.example/contacts">Контакты</a>
    </body></html>
    """
    contacts = extract_contacts(html, "https://example-jasy-azik.example/")
    kinds = {contact.kind for contact in contacts}
    assert "phone" in kinds
    assert "email" in kinds
    assert "whatsapp" in kinds
    # Every contact carries the URL it was found at.
    assert all(contact.source_url == "https://example-jasy-azik.example/" for contact in contacts)


def test_extract_contacts_ignores_short_digit_runs():
    from app.enrichment import extract_contacts

    contacts = extract_contacts("<p>код 123 и номер 4567890123456</p>", "https://x.example/")
    phones = [c.value for c in contacts if c.kind == "phone"]
    assert all(len("".join(ch for ch in p if ch.isdigit())) >= 10 for p in phones)


def test_enrichment_skips_forbidden_urls():
    """A supplier site under a forbidden path is skipped, not fetched."""
    import asyncio

    from app.enrichment import enrich_from_site

    class FakeProvider:
        async def summarize(self, prompt):
            return "[]"

    result = asyncio.run(enrich_from_site(
        "https://satom.ru/search/ovoshchi", FakeProvider(), "Тест",
    ))
    assert result == []


def test_contacts_are_stored_with_source_url(store):
    store.upsert_supplier({"supplier_id": "2gis:1", "name": "Тест", "source": "2gis"})
    store.upsert_contact({
        "contact_id": "2gis:1:phone:+79991234567",
        "supplier_id": "2gis:1",
        "kind": "phone", "value": "+7 999 123-45-67",
        "source_url": "https://example-jasy-azik.example/",
        "verified": 1, "confidence": 0.9,
    })
    contacts = store.list_contacts("2gis:1")
    assert len(contacts) == 1
    assert contacts[0]["source_url"] == "https://example-jasy-azik.example/"
    assert contacts[0]["verified"] == 1


# --- enrichment endpoint --------------------------------------------------
def test_enrich_rejects_client_supplied_objects():
    from fastapi.testclient import TestClient
    from app.main import app

    with TestClient(app) as client:
        response = client.post("/api/enrich", json={"suppliers": [{"website": "http://x"}]})
        assert response.status_code == 422


def test_enrich_requires_supplier_ids():
    from fastapi.testclient import TestClient
    from app.main import app

    with TestClient(app) as client:
        response = client.post("/api/enrich", json={})
        assert response.status_code == 422


def test_enrich_rejects_too_many_suppliers():
    from fastapi.testclient import TestClient
    from app.main import app

    with TestClient(app) as client:
        response = client.post("/api/enrich", json={"supplier_ids": [f"2gis:{i}" for i in range(50)]})
        assert response.status_code == 422

# --- live mode gating -----------------------------------------------------
def test_key_in_mock_mode_does_not_enable_live_adapter(monkeypatch):
    """A key in a local .env must not silently switch to live calls.

    The 2GIS key is restricted to the server IP, so a local live call
    would be rejected and would burn attempts for nothing. MODE is the
    switch, not the presence of the key.
    """
    from fastapi.testclient import TestClient
    from app.main import app

    monkeypatch.setenv("TWOGIS_API_KEY", "some-key-local-should-not-be-used")
    monkeypatch.setenv("MODE", "mock")

    with TestClient(app) as client:
        sources = client.get("/api/sources").json()["sources"]
        names = [s["name"] for s in sources]
        assert "2gis-live" not in names
        assert "2gis" in names


def test_mode_live_with_key_registers_live_adapter(monkeypatch):
    """On the server MODE=live and the live adapter is registered.

    The source keeps its name in both modes - the panel says "2gis" either
    way - and the mode says where the data comes from. The live and the
    fixture variant are the same source, so the panel must not show it
    twice.
    """
    from fastapi.testclient import TestClient
    from app.main import app

    monkeypatch.setenv("TWOGIS_API_KEY", "server-key")
    monkeypatch.setenv("MODE", "live")

    with TestClient(app) as client:
        sources = client.get("/api/sources").json()["sources"]

    names = [s["name"] for s in sources]
    assert "2gis" in names
    assert "2gis-live" not in names
    # The source appears once, and it says it is live.
    assert names.count("2gis") == 1
    twogis = next(s for s in sources if s["name"] == "2gis")
    assert twogis["mode"] == "live"

# --- watermark, CSP, .env --------------------------------------------------
def test_watermark_is_present_in_health_and_headers():
    from fastapi.testclient import TestClient
    from app.main import BUILD_WATERMARK, app

    with TestClient(app) as client:
        body = client.get("/health").json()
        assert body["watermark"] == BUILD_WATERMARK
        response = client.get("/health")
        assert response.headers["X-Build-Watermark"] == BUILD_WATERMARK


def test_watermark_is_present_in_openapi_info():
    from fastapi.testclient import TestClient
    from app.main import BUILD_WATERMARK, app

    with TestClient(app) as client:
        schema = client.get("/openapi.json").json()
        assert schema["info"]["x-build-watermark"] == BUILD_WATERMARK
        assert schema["info"]["x-evaluation-build"] is True


def test_csp_has_no_unsafe_inline():
    from fastapi.testclient import TestClient
    from app.main import app

    with TestClient(app) as client:
        csp = client.get("/health").headers["Content-Security-Policy"]
        assert "unsafe-inline" not in csp
        assert "script-src 'self'" in csp
        assert "style-src 'self'" in csp
        assert "font-src 'self'" in csp


def test_env_file_is_loaded_from_disk(tmp_path, monkeypatch):
    """A local run reads .env, so the owner token is present without
    the operator having to source it by hand."""
    import os

    from app.main import load_env_file

    env_path = tmp_path / ".env"
    env_path.write_text("OWNER_TOKEN=from-file\n", encoding="utf-8")

    monkeypatch.delenv("OWNER_TOKEN", raising=False)
    monkeypatch.setenv("FSF_ENV_FILE", str(env_path))

    load_env_file()
    assert os.environ.get("OWNER_TOKEN") == "from-file"
    monkeypatch.delenv("OWNER_TOKEN", raising=False)


def test_real_environment_wins_over_env_file(tmp_path, monkeypatch):
    """A variable already in the environment is not overridden by .env."""
    import os

    from app.main import load_env_file

    env_path = tmp_path / ".env"
    env_path.write_text("OWNER_TOKEN=from-file\n", encoding="utf-8")

    monkeypatch.setenv("FSF_ENV_FILE", str(env_path))
    monkeypatch.setenv("OWNER_TOKEN", "from-environment")

    load_env_file()
    assert os.environ.get("OWNER_TOKEN") == "from-environment"

