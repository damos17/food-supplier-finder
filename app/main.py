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

import json
import logging
import os
import uuid
from contextlib import asynccontextmanager
from typing import Any

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from .adapters.base import AdapterRegistry
from .adapters.twogis import TwoGisAdapter, TwoGisLiveAdapter
from .budget import BudgetManager
from .geo import list_cities, resolve_city
from .llm import build_provider, build_summarizer_prompt
from .logging_utils import install_masking_filter, mask_secrets
from .search import SearchService
from .store import SQLiteStore

MAX_NOTE_LENGTH = 2000
VERSION = "0.1.0"

log = logging.getLogger(__name__)

install_masking_filter()
logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO").upper(),
    format="%(asctime)s %(levelname)s %(name)s %(message)s",
)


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
    store = SQLiteStore(os.getenv("DB_PATH", "data/foodsupplier.db"))
    budget = BudgetManager(store)
    registry = AdapterRegistry()

    key = os.getenv("TWOGIS_API_KEY", "").strip()
    if key:
        registry.register(TwoGisLiveAdapter(
            api_key=key,
            base_url=os.getenv("TWOGIS_BASE_URL", "https://catalog.api.2gis.com/3.0"),
        ))
    registry.register(TwoGisAdapter())

    app.state.store = store
    app.state.budget = budget
    app.state.registry = registry
    app.state.service = SearchService(
        store, budget, registry,
        cache_ttl=int(os.getenv("CACHE_TTL_SECONDS", "3600")),
    )
    app.state.llm = build_provider()
    log.info("started: mode=%s sources=%s", os.getenv("MODE", "mock"), registry.names())
    yield
    store.cache_purge_expired()


app = FastAPI(title="Food Supplier Finder", version=VERSION, lifespan=lifespan)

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
    response.headers["Content-Security-Policy"] = (
        "default-src 'self'; object-src 'none'; base-uri 'none'; frame-ancestors 'none'; "
        "img-src 'self' data:; connect-src 'self'; style-src 'self' 'unsafe-inline'; "
        "script-src 'self' 'unsafe-inline'"
    )
    return response


@app.get("/health")
def health() -> dict[str, Any]:
    return {
        "status": "ok",
        "version": VERSION,
        "mode": os.getenv("MODE", "mock"),
        "llm_provider": os.getenv("LLM_PROVIDER", "mock"),
    }


@app.get("/api/sources")
def sources() -> dict[str, Any]:
    registry: AdapterRegistry = app.state.registry
    return {
        "sources": [
            {"name": adapter.name, "available": adapter.available()}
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
    decision = budget.check(ip, request.headers.get("x-owner-token"))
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
    owner_token = request.headers.get("x-owner-token")
    try:
        outcome = await service.search(
            q, city, ip, owner_token=owner_token, source=source, limit=limit
        )
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc

    payload = mask_secrets(outcome.to_payload())
    status = 200
    if outcome.degraded:
        status = 200  # degraded mode still answers, with an explicit reason
    return JSONResponse(status_code=status, content=payload)


@app.get("/api/suppliers")
def suppliers(city: str | None = Query(default=None, max_length=100),
               category: str | None = Query(default=None, max_length=100)) -> dict[str, Any]:
    store: SQLiteStore = app.state.store
    return {"suppliers": store.list_suppliers(city=city, category=category)}


@app.get("/api/suppliers/{supplier_id}")
def supplier_detail(supplier_id: str) -> dict[str, Any]:
    store: SQLiteStore = app.state.store
    supplier = store.get_supplier(supplier_id)
    if not supplier:
        raise HTTPException(status_code=404, detail="supplier not found")
    return {
        "supplier": supplier,
        "offers": store.list_offers(supplier_id),
        "notes": store.list_notes(supplier_id),
    }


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
    note = store.add_note(uuid.uuid4().hex, supplier_id, text,
                          str(body.get("author", "")).strip() or None)
    return {"note": mask_secrets(note)}


@app.post("/api/summary")
async def summary(request: Request) -> dict[str, Any]:
    try:
        body = await request.json()
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise HTTPException(status_code=422, detail="body must be valid UTF-8 JSON") from exc
    if not isinstance(body, dict):
        raise HTTPException(status_code=422, detail="body must be a JSON object")
    suppliers_in = body.get("suppliers") or []
    if not isinstance(suppliers_in, list):
        raise HTTPException(status_code=422, detail="suppliers must be a list")
    provider = app.state.llm
    prompt = build_summarizer_prompt(suppliers_in)
    text = await provider.summarize(prompt)
    return {"summary": mask_secrets(text), "telemetry": provider.last_telemetry}
