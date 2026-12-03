# Copyright (c) 2026 Daniil Apukhtin. Provided for evaluation purposes only. All rights reserved. See LICENSE.
"""FastAPI application: search endpoint, source panel, notes, health.

Security decisions implemented here:
  * X-Forwarded-For is honoured ONLY when the request comes from a trusted
    proxy (Caddy). Otherwise the socket peer address is used. This is the
    client IP used for the per-IP limit, so spoofing XFF must not be possible.
  * Notes are length-limited and escaped on render; the API returns them
    JSON-escaped and the templates escape on output too.
  * Security headers on every response.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import secrets
import uuid
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from .adapters.base import AdapterRegistry
from .adapters.satu import SatuAdapter, SatuLiveAdapter
from .adapters.satom import SatomAdapter, SatomLiveAdapter
from .adapters.twogis import TwoGisAdapter, TwoGisLiveAdapter
from .budget import BudgetManager
from .adapters.satu import FORBIDDEN_PATH_MARKERS as SATU_FORBIDDEN_PATH_MARKERS
from .enrichment import (
    FORBIDDEN_PATH_MARKERS as ENRICHMENT_FORBIDDEN_PATH_MARKERS,
    read_supplier_site,
)
from .geo import list_cities, resolve_city
from .llm import MockLLMProvider, build_provider, build_summarizer_prompt
from .llm_fallback import FallbackLLMProvider, LLMUnavailable, build_provider_chain
from .logging_utils import install_masking_filter, mask_secrets, quiet_third_party_loggers
from .product import with_product_fields
from .scoring import build_why_contact_prompt
from .search import SearchService
from .store import SQLiteStore

MAX_NOTE_LENGTH = 2000
# Notes per IP per hour, for anonymous users.
NOTES_PER_IP_PER_HOUR = 20
# Suppliers per LLM summary call.
MAX_SUMMARY_SUPPLIERS = 20
# Suppliers per enrichment call.
MAX_ENRICH_SUPPLIERS = 20
VERSION = "0.2.0"

# How many suppliers are sent to the model for the "why contact" lines.
# The answer is one JSON line per supplier and the model writes its
# reasoning before the array, so the list has to stay short enough for the
# answer to fit into the token budget. Measured: ten suppliers parse every
# time, twenty come back cut in the middle.
WHY_CONTACT_LIMIT = 10

# Build watermark. The value is kept out of the README on purpose: it marks
# this build as produced for a specific evaluation run.
BUILD_WATERMARK = "9c4f2a17b8e35d06"

log = logging.getLogger(__name__)

# How many supplier sites are fetched at the same time. Three keeps the
# answer quick without hammering somebody else's server.
ENRICH_CONCURRENCY = 3


def robots_markers_for(site_url: str) -> tuple[str, ...]:
    """The crawl rules of the site the page comes from.

    A card of satu.kz goes by the rules of satu.kz: its robots.txt
    forbids a query string, and the address of the card comes from the
    page, so it has to be checked before it is fetched.
    """
    host = (urlparse(site_url).hostname or "").lower()
    if host == "satu.kz" or host.endswith(".satu.kz"):
        return SATU_FORBIDDEN_PATH_MARKERS
    return ENRICHMENT_FORBIDDEN_PATH_MARKERS

# Logging is configured BEFORE masking is installed: the handler filter pass
# needs the handlers to exist.
logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO").upper(),
    format="%(asctime)s %(levelname)s %(name)s %(message)s",
)
install_masking_filter()
quiet_third_party_loggers()


def load_env_file() -> None:
    """Load .env into the process environment.

    The app reads configuration from the environment. On the server the
    environment is set by the container, but a local run would silently
    start without the owner token unless the operator remembered to source
    .env. Reading it here makes a local run behave like the server.

    Real environment variables win: .env never overrides them.
    """
    try:
        from dotenv import load_dotenv
    except ImportError:
        return
    env_path = env_file_path()
    if env_path and env_path.exists():
        load_dotenv(env_path, override=False)


def env_file_path() -> Path:
    """Path of the .env file: next to the app package, or $FSF_ENV_FILE."""
    override = os.getenv("FSF_ENV_FILE", "").strip()
    if override:
        return Path(override)
    return Path(__file__).resolve().parent.parent / ".env"


def owner_token(request: Request) -> str | None:
    """Extract the owner token from the Authorization header.

    The token travels as `Authorization: Bearer <token>`. Caddy redacts the
    Authorization header in its access log, so the token never lands in the
    proxy log.

    There is deliberately no fallback to X-Owner-Token: Caddy does not
    redact custom headers, so that path leaked the token into the access
    log in clear text. One way in, one way out.
    """
    authorization = request.headers.get("authorization", "")
    if authorization.lower().startswith("bearer "):
        candidate = authorization[7:].strip()
        if candidate:
            return candidate
    return None


def note_session(request: Request) -> str:
    """Session id for anonymous note writers.

    Taken from the session cookie if present, otherwise a new id is minted
    and returned to the client in a Set-Cookie header. Notes are private to
    the session that wrote them.
    """
    existing = request.cookies.get("fsf_session")
    if existing and len(existing) <= 64:
        return existing
    return secrets.token_urlsafe(24)


def _trusted_proxies() -> set[str]:
    raw = os.getenv("TRUSTED_PROXIES", "127.0.0.1")
    return {p.strip() for p in raw.split(",") if p.strip()}


def client_ip(request: Request) -> str:
    """Resolve the client IP.

    X-Forwarded-For is trusted only when the immediate peer is a trusted
    proxy (Caddy). A direct client can spoof XFF; it must not be able to
    escape the per-IP limit.
    """
    peer = request.client.host if request.client else "unknown"
    if peer not in _trusted_proxies():
        return peer

    forwarded = request.headers.get("x-forwarded-for", "")
    if not forwarded:
        return peer
    # Left-most entry is the original client.
    candidate = forwarded.split(",")[0].strip()
    return candidate or peer


@asynccontextmanager
async def lifespan(app: FastAPI):
    load_env_file()
    store = SQLiteStore(os.getenv("DB_PATH", "data/foodsupplier.db"))
    budget = BudgetManager(store)
    registry = AdapterRegistry()

    key = os.getenv("TWOGIS_API_KEY", "").strip()
    # MODE is authoritative: live calls only when MODE=live. A key sitting
    # in a local .env must not silently switch the adapter to live - the
    # 2GIS key is restricted to the server IP, so a local live call would
    # be rejected and would burn attempts for nothing.
    mode = os.getenv("MODE", "mock").strip().lower()
    if mode == "live" and key:
        registry.register_source(TwoGisLiveAdapter(
            api_key=key,
            base_url=os.getenv("TWOGIS_BASE_URL", "https://catalog.api.2gis.com/3.0"),
        ))
    else:
        if key and mode != "live":
            log.info("TWOGIS_API_KEY is set but MODE=%s: staying on fixtures", mode)
        registry.register_source(TwoGisAdapter())

    if os.getenv("SATOM_MODE", "fixture").lower() == "live":
        registry.register_source(SatomLiveAdapter())
    else:
        registry.register_source(SatomAdapter())

    # satu.kz is the source that actually covers Kazakhstan: satom only
    # mirrors Russian cities. Both can be registered - the panel shows every
    # source and the search merges the results.
    if os.getenv("SATU_MODE", "fixture").lower() == "live":
        registry.register_source(SatuLiveAdapter())
    else:
        registry.register_source(SatuAdapter())

    app.state.store = store
    app.state.budget = budget
    app.state.registry = registry
    app.state.service = SearchService(
        store, budget, registry,
        cache_ttl=int(os.getenv("CACHE_TTL_SECONDS", "3600")),
        # satu.kz is the default: it is the source that carries the prices
        # and, after the enrichment, the phone of the supplier. 2GIS is a
        # directory - it lists the companies well but without the prices,
        # and its phone is a paid field.
        default_source=os.getenv("DEFAULT_SOURCE", "satu"),
    )
    app.state.llm = build_provider_chain()
    log.info(
        "started: mode=%s sources=%s",
        os.getenv("MODE", "mock"),
        [(adapter.identity(), adapter.mode) for adapter in registry.all()],
    )
    yield
    store.cache_purge_expired()


app = FastAPI(
    title="Food Supplier Finder",
    version=VERSION,
    lifespan=lifespan,
    description="Поиск поставщиков продуктов питания: 2GIS Places, каталоги, "
                "контакты с сайтов поставщиков.",
)


def custom_openapi() -> dict[str, Any]:
    """OpenAPI schema with the build watermark in info."""
    if app.openapi_schema:
        return app.openapi_schema
    from fastapi.openapi.utils import get_openapi

    schema = get_openapi(
        title=app.title,
        version=app.version,
        description=app.description,
        routes=app.routes,
    )
    schema["info"]["x-build-watermark"] = BUILD_WATERMARK
    schema["info"]["x-evaluation-build"] = True
    app.openapi_schema = schema
    return schema


app.openapi = custom_openapi

_static_dir = os.path.join(os.path.dirname(os.path.dirname(__file__)), "static")
_templates_dir = os.path.join(os.path.dirname(os.path.dirname(__file__)), "templates")
if os.path.isdir(_static_dir):
    app.mount("/static", StaticFiles(directory=_static_dir), name="static")
_templates = Jinja2Templates(directory=_templates_dir) if os.path.isdir(_templates_dir) else None


@app.get("/")
def index(request: Request):
    if _templates is None:
        raise HTTPException(status_code=404, detail="templates not found")
    return _templates.TemplateResponse(
        request, "index.html", {"app_name": "Поиск поставщиков продуктов"}
    )


@app.middleware("http")
async def security_headers(request: Request, call_next):
    response = await call_next(request)
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Referrer-Policy"] = "no-referrer"
    response.headers["Permissions-Policy"] = "camera=(), microphone=(), geolocation=()"
    # Build watermark: identifies this evaluation build.
    response.headers["X-Build-Watermark"] = BUILD_WATERMARK
    # No unsafe-inline: the UI has no inline scripts or styles, and the
    # fonts are self-hosted, so nothing needs it.
    response.headers["Content-Security-Policy"] = (
        "default-src 'self'; object-src 'none'; base-uri 'none'; frame-ancestors 'none'; "
        "img-src 'self' data:; connect-src 'self'; style-src 'self'; script-src 'self'; "
        "font-src 'self'"
    )
    return response


@app.get("/health")
def health() -> dict[str, Any]:
    return {
        "status": "ok",
        "version": VERSION,
        "watermark": BUILD_WATERMARK,
        "mode": os.getenv("MODE", "mock"),
        "llm_provider": os.getenv("LLM_PROVIDER", "mock"),
    }


@app.get("/api/demo-queries")
def demo_queries() -> dict[str, Any]:
    """The demo queries, with the city of each.

    The list comes from the same place the warm-up takes it from, so the
    hints under the search field and the pinned answers cannot drift
    apart.
    """
    from .prewarm import DEMO_QUERIES

    return {
        "queries": [
            {
                "query": q.query,
                "city": q.city,
                "source": q.source,
                "shows": q.shows,
            }
            for q in DEMO_QUERIES
        ]
    }


@app.get("/api/sources")
def sources() -> dict[str, Any]:
    """The source panel.

    `name` is the identity of the source and does not change with the mode:
    the same source reads "satu" whether the data comes from the fixtures or
    from the site. `mode` says where the data comes from right now.

    `reason` says why a source cannot serve this region, when it cannot.
    The code is stable so the front end can show an honest text: a source
    that simply has no data for Kazakhstan is not a technical failure, and
    the panel must not make it look like one.
    """
    registry: AdapterRegistry = app.state.registry
    default_source = app.state.service.default_source
    return {
        "sources": [
            {
                "name": adapter.identity(),
                "available": adapter.available(),
                "reason": adapter.reason,
                "mode": adapter.mode,
                "default": adapter.identity() == default_source,
            }
            for adapter in registry.all()
        ]
    }


@app.get("/api/cities")
def cities() -> dict[str, Any]:
    return {"cities": [{"name": c.name, "latitude": c.latitude, "longitude": c.longitude}
                        for c in list_cities()]}


@app.get("/api/limits")
def limits(request: Request) -> dict[str, Any]:
    budget: BudgetManager = app.state.budget
    ip = client_ip(request)
    decision = budget.check(ip, owner_token(request))
    return {
        "total_used": decision.total_used,
        "total_limit": decision.total_limit,
        "ip_used": decision.ip_used,
        "ip_limit": decision.ip_limit,
        "bypassed": decision.bypassed,
    }


@app.post("/api/search")
async def search(
    request: Request,
    q: str = Query(..., min_length=2, max_length=200),
    city: str | None = Query(default=None, max_length=100),
    source: str | None = Query(default=None, max_length=40),
    limit: int = Query(default=20, ge=1, le=50),
) -> JSONResponse:
    service: SearchService = app.state.service
    ip = client_ip(request)
    try:
        outcome = await service.search(
            q, city, ip, owner_token=owner_token(request), source=source, limit=limit
        )
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc

    payload = mask_secrets(outcome.to_payload())
    # Every supplier carries the product fields. The facts come from the
    # supplier's own site and were read during enrichment.
    store: SQLiteStore = app.state.store
    rows = payload.get("suppliers") or []
    supplier_ids = [row.get("supplier_id", "") for row in rows]
    facts = store.facts_for_suppliers(supplier_ids)
    # The phone of the supplier, if the enrichment found one. The source
    # row of satu.kz carries the product and the page, not the contact, so
    # the phone comes from the contacts that were read from the site.
    contacts = store.contacts_for_suppliers(supplier_ids)
    rows = [_with_stored_phone(row, contacts.get(row.get("supplier_id", ""), []))
            for row in rows]
    enriched = with_product_fields(rows, facts)

    # The one field the LLM writes. It is only asked for when there is
    # something to say and a budget slot is available; a failure leaves the
    # field null and the rest of the answer untouched.
    #
    # A repeated query comes from the cache with the lines already in it,
    # and the model is not asked again: the daily budget is small and a
    # demo that reloads the page must not spend it.
    if enriched and not payload.get("degraded"):
        why = service.cached_why_contact(outcome.cache_key)
        if not why:
            why = await _why_contact_for(enriched, request)
            if why:
                service.cache_why_contact(outcome.cache_key, why)
        for row in enriched:
            line = why.get(row.get("supplier_id", ""))
            if line:
                row["why_contact"] = line

    payload["suppliers"] = enriched
    return JSONResponse(status_code=200, content=payload)


def _with_stored_phone(row: dict[str, Any], contacts: list[dict[str, Any]]) -> dict[str, Any]:
    """The phone of the supplier, if the enrichment found one.

    The contacts live in the database: they were read from the supplier's
    own site. The row of the source does not always have a phone - the
    satu.kz page carries the product, not the contact - so the phone is
    taken from what the enrichment found. A verified contact wins over an
    unverified one, and the one with the higher confidence wins between
    two of the same kind. A row that already has a phone keeps it.
    """
    if row.get("phone"):
        return row
    phones = [
        contact for contact in contacts
        if contact.get("kind") == "phone" and contact.get("value")
    ]
    if not phones:
        return row
    best = max(phones, key=lambda contact: (
        1 if contact.get("verified") else 0,
        contact.get("confidence") or 0.0,
    ))
    return {**row, "phone": best.get("value")}


async def _why_contact_for(
    suppliers: list[dict[str, Any]],
    request: Request,
) -> dict[str, str]:
    """Ask the LLM why to contact the top suppliers.

    The LLM budget is respected: no slot, no question. The request never
    fails because of this - an unavailable provider leaves the field null.

    Only the first ten suppliers are sent. The answer is a JSON array with
    one line per supplier, and the model writes its reasoning before the
    array: with twenty suppliers the answer does not fit into the token
    budget, comes back cut in the middle and does not parse at all - the
    field stays empty without any visible error. Ten lines parse every
    time, and the lines are for the suppliers that are shown at the top.
    """
    from .why_contact import build_why_contact, parse_why_contact

    suppliers = suppliers[:WHY_CONTACT_LIMIT]
    # The lines may already be there from the cache. Then the model is not
    # asked: it is the expensive part, and the budget is per day.
    if all(row.get("why_contact") for row in suppliers):
        return {}
    budget: BudgetManager = app.state.budget
    ip = client_ip(request)
    token = owner_token(request)
    provider = app.state.llm

    # The mock provider returns prose, not the JSON this field needs. Asking
    # it would spend a budget slot for an answer that cannot be used.
    if isinstance(provider, MockLLMProvider):
        return {}

    def take_slot() -> bool:
        return budget.reserve_llm(ip, token).allowed

    try:
        if isinstance(provider, FallbackLLMProvider):
            # The chain takes a slot per provider attempt and returns the
            # raw answer, which is parsed here.
            raw = await provider.summarize(
                build_why_contact_prompt(suppliers), slot=take_slot
            )
            return parse_why_contact(raw, suppliers)

        if not take_slot():
            return {}
        return await build_why_contact(suppliers, provider)
    except Exception as exc:  # noqa: BLE001 - the line is optional
        log.warning("why_contact failed: %s", type(exc).__name__)
        return {}


@app.get("/api/suppliers")
def suppliers(city: str | None = Query(default=None, max_length=100),
               category: str | None = Query(default=None, max_length=100)) -> dict[str, Any]:
    store: SQLiteStore = app.state.store
    rows = store.list_suppliers(city=city, category=category)
    facts = store.facts_for_suppliers([row.get("supplier_id", "") for row in rows])
    return {"suppliers": with_product_fields(rows, facts)}


@app.get("/api/suppliers/{supplier_id}")
def supplier_detail(supplier_id: str, request: Request) -> dict[str, Any]:
    store: SQLiteStore = app.state.store
    supplier = store.get_supplier(supplier_id)
    if not supplier:
        raise HTTPException(status_code=404, detail="supplier not found")
    facts = store.list_facts(supplier_id)
    return {
        "supplier": with_product_fields([supplier], {supplier_id: facts})[0],
        "offers": store.list_offers(supplier_id),
        "contacts": store.list_contacts(supplier_id),
        "notes": store.list_notes(supplier_id, session_id=note_session(request)),
    }


@app.post("/api/enrich")
async def enrich(request: Request) -> dict[str, Any]:
    """Enrich suppliers with contacts from their own sites.

    The list comes from the DATABASE by id, never from the request body.
    The budget is checked first: enrichment is a live network operation and
    must not be free for anonymous callers.
    """
    try:
        body = await request.json()
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise HTTPException(status_code=422, detail="body must be valid UTF-8 JSON") from exc
    if not isinstance(body, dict):
        raise HTTPException(status_code=422, detail="body must be a JSON object")

    ids = body.get("supplier_ids")
    if not isinstance(ids, list) or not ids:
        raise HTTPException(status_code=422, detail="supplier_ids must be a non-empty list")
    if len(ids) > MAX_ENRICH_SUPPLIERS:
        raise HTTPException(
            status_code=422,
            detail=f"no more than {MAX_ENRICH_SUPPLIERS} suppliers per enrichment call",
        )

    budget: BudgetManager = app.state.budget
    ip = client_ip(request)
    token = owner_token(request)
    # The slot is reserved before the first network call, not after the last
    # one: a check followed by a consume lets parallel requests pass the
    # check together and then all spend the same quota.
    decision = budget.reserve(ip, token)
    if not decision.allowed:
        raise HTTPException(
            status_code=429, detail="Лимит живых поисков исчерпан — показан кэш",
        )

    store: SQLiteStore = app.state.store
    provider = app.state.llm
    enriched: list[dict[str, Any]] = []

    def take_llm_slot() -> bool:
        """Reserve one LLM call. Every provider attempt takes its own."""
        return budget.reserve_llm(ip, token).allowed

    # The sites are fetched a few at a time. One supplier at a time took
    # half a minute for a category; three at a time keeps the answer
    # quick and still does not push hard on anybody else's server.
    semaphore = asyncio.Semaphore(ENRICH_CONCURRENCY)
    # The cards of the companies are kept for the length of the call:
    # several suppliers of one company share a card, and the company is
    # asked once.
    cards: dict[str, tuple[str, str]] = {}

    async def enrich_one(supplier_id: str) -> dict[str, Any]:
        supplier = store.get_supplier(supplier_id)
        if supplier is None:
            return {"supplier_id": supplier_id, "contacts": [],
                    "reason": "Поставщик не найден"}
        site = supplier.get("website")
        if not site:
            return {"supplier_id": supplier_id, "contacts": [],
                    "reason": "Сайт поставщика не указан"}
        async with semaphore:
            # One request to the supplier's site: the contacts and the
            # product facts come from the same page, so it is downloaded
            # once.
            contacts, facts, _html = await read_supplier_site(
                site, provider, supplier.get("name") or supplier_id,
                slot=take_llm_slot, cards=cards,
                markers=robots_markers_for(site),
            )
        for contact in contacts:
            store.upsert_contact({
                "contact_id": f"{supplier_id}:{contact.kind}:{contact.value}",
                "supplier_id": supplier_id,
                **contact.to_row(),
            })
        for fact in facts:
            store.upsert_fact(fact.to_row(supplier_id))
        return {
            "supplier_id": supplier_id,
            "contacts": [c.to_row() for c in contacts],
            "facts": [f.to_row(supplier_id) for f in facts],
        }

    wanted: list[str] = []
    for supplier_id in ids:
        if not isinstance(supplier_id, str):
            raise HTTPException(status_code=422, detail="supplier_ids must be strings")
        wanted.append(supplier_id)

    enriched = list(await asyncio.gather(*(enrich_one(sid) for sid in wanted)))

    return {"enriched": enriched}


@app.post("/api/suppliers/{supplier_id}/notes")
async def add_note(supplier_id: str, request: Request) -> dict[str, Any]:
    # A malformed or non-UTF-8 body is a client error, not a server error.
    try:
        body = await request.json()
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise HTTPException(status_code=422, detail="body must be valid UTF-8 JSON") from exc
    if not isinstance(body, dict):
        raise HTTPException(status_code=422, detail="body must be a JSON object")
    text = str(body.get("body", "")).strip()
    if not text:
        raise HTTPException(status_code=422, detail="body is required")
    if len(text) > MAX_NOTE_LENGTH:
        raise HTTPException(status_code=422, detail=f"note is too long, max {MAX_NOTE_LENGTH} chars")
    store: SQLiteStore = app.state.store
    if not store.get_supplier(supplier_id):
        raise HTTPException(status_code=404, detail="supplier not found")

    session_id = note_session(request)
    ip = client_ip(request)
    if not store.check_note_rate(session_id, ip, NOTES_PER_IP_PER_HOUR):
        raise HTTPException(
            status_code=429,
            detail=f"Не больше {NOTES_PER_IP_PER_HOUR} заметок в час с одного IP",
        )

    note = store.add_note(uuid.uuid4().hex, supplier_id, text,
                          str(body.get("author", "")).strip() or None,
                          session_id=session_id)
    response = JSONResponse(content={"note": mask_secrets(note)})
    response.set_cookie(
        "fsf_session", session_id, httponly=True, samesite="lax", max_age=60 * 60 * 24 * 30,
    )
    return response


@app.post("/api/summary")
async def summary(request: Request) -> dict[str, Any]:
    """Summarise suppliers.

    The supplier list comes from the DATABASE by id, never from the request
    body: the body carries only ids, so a caller cannot inject arbitrary text
    into the prompt or make the backend spend LLM quota on a list of its own
    making. The budget is checked first, so an anonymous caller cannot burn
    MiniMax quota.
    """
    try:
        body = await request.json()
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise HTTPException(status_code=422, detail="body must be valid UTF-8 JSON") from exc
    if not isinstance(body, dict):
        raise HTTPException(status_code=422, detail="body must be a JSON object")

    ids = body.get("supplier_ids")
    if ids is None:
        # Legacy shape: a list of supplier dicts straight from the client.
        # Rejected - it is the injection vector @security flagged.
        raise HTTPException(
            status_code=422,
            detail="send supplier_ids, not supplier objects",
        )
    if not isinstance(ids, list):
        raise HTTPException(status_code=422, detail="supplier_ids must be a list")
    if not ids:
        raise HTTPException(status_code=422, detail="supplier_ids is required")
    if len(ids) > MAX_SUMMARY_SUPPLIERS:
        raise HTTPException(
            status_code=422,
            detail=f"no more than {MAX_SUMMARY_SUPPLIERS} suppliers per summary",
        )

    budget: BudgetManager = app.state.budget
    ip = client_ip(request)
    token = owner_token(request)
    # Reserved before the LLM call, not after it: a check followed by a
    # consume lets parallel requests pass the check together.
    decision = budget.reserve(ip, token)
    if not decision.allowed:
        raise HTTPException(
            status_code=429,
            detail="Лимит живых поисков исчерпан — показан кэш",
        )

    store: SQLiteStore = app.state.store
    suppliers_in = []
    for supplier_id in ids:
        if not isinstance(supplier_id, str):
            raise HTTPException(status_code=422, detail="supplier_ids must be strings")
        supplier = store.get_supplier(supplier_id)
        if supplier is None:
            continue
        suppliers_in.append(supplier)
    if not suppliers_in:
        raise HTTPException(status_code=404, detail="no matching suppliers")

    provider = app.state.llm
    prompt = build_summarizer_prompt(suppliers_in)

    # The LLM budget slot is taken per provider attempt, inside the chain: a
    # summary that falls back from MiniMax to OpenCode Go spends quota on both
    # providers, so both attempts are counted. The slot is never returned.
    def take_slot() -> bool:
        return budget.reserve_llm(ip, token).allowed

    try:
        if isinstance(provider, FallbackLLMProvider):
            text = await provider.summarize(prompt, slot=take_slot)
        else:
            # A single provider: take the slot here.
            if not take_slot():
                raise HTTPException(
                    status_code=429,
                    detail="Лимит ИИ-запросов исчерпан — показан кэш",
                )
            text = await provider.summarize(prompt)
    except LLMUnavailable as exc:
        # The exception carries a provider name and a short reason only - no
        # base URL, no key, no provider response body.
        log.warning("LLM summary unavailable: provider=%s reason=%s",
                    exc.provider, exc.reason)
        if exc.reason == "budget exhausted":
            raise HTTPException(
                status_code=429,
                detail="Лимит ИИ-запросов исчерпан — показан кэш",
            ) from exc
        raise HTTPException(
            status_code=503,
            detail="ИИ-сравнение сейчас недоступно. Таблица выше — обычные данные без объяснений от ИИ.",
        ) from exc
    except HTTPException:
        raise
    except Exception as exc:
        log.warning("LLM summary failed: %s", type(exc).__name__)
        raise HTTPException(
            status_code=503,
            detail="ИИ-сравнение сейчас недоступно. Таблица выше — обычные данные без объяснений от ИИ.",
        ) from exc
    return {"summary": mask_secrets(text), "telemetry": provider.last_telemetry}
