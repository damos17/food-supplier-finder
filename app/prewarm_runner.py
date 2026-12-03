# Copyright (c) 2026 Daniil Apukhtin. Provided for evaluation purposes only. All rights reserved. See LICENSE.
"""The work of the warm-up, kept apart from the command that starts it.

The command is in `app.prewarm`; this module does the work, so the
pieces can be tested without starting the application.

Three things can go wrong with a pinned demo, and this module exists to
stop each of them before a real reviewer ever sees it:

  1. A degraded or empty answer gets pinned anyway, and the demo shows
     an empty table for three weeks. -> a query is only pinned when it
     came back with suppliers and did not degrade.
  2. A re-fetch of an already-pinned query quietly un-pins it (a plain
     `cache_put` upsert does that). -> `SQLiteStore.cache_put` now keeps
     the higher of the old and the new `is_pinned`, and the warm-up
     always re-pins explicitly besides.
  3. `--pin-only` is run against a query whose cache entry has expired
     or whose lines were never written, and it pins an empty shell
     without telling anyone. -> it checks both halves of the answer and
     refuses, loudly, if either is missing or empty.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any

from .prewarm import DEMO_QUERIES, DemoQuery

log = logging.getLogger(__name__)

# How many suppliers of the top are enriched and given a line of the
# model. The rest of the list keeps the price and the source.
ENRICH_TOP = 5


@dataclass
class WarmResult:
    """What happened to one demo query during a warm-up or a pin-only run."""

    query: str
    city: str
    suppliers: int = 0
    with_phone: int = 0
    why_lines: int = 0
    pinned: bool = False
    # Set when the query was not pinned. Empty means it was pinned, or
    # pinning was never attempted (a plain --no-pin run).
    skip_reason: str = ""
    why_text: dict[str, str] = field(default_factory=dict)


def resolved_cache_key(service: Any, demo: DemoQuery) -> str:
    """The cache key `service.search()` would compute for this query.

    Built the same way the search path builds it - the city resolved
    through the same reference table, the source resolved to its
    identity - so `--pin-only` looks for the record under the same key
    the warm-up wrote it under, not a hand-rolled approximation of it.
    """
    from .geo import resolve_city

    adapter = service.registry.get_by_identity(demo.source) or service.registry.get(demo.source)
    source_name = adapter.identity() if adapter is not None else demo.source
    city = resolve_city(demo.city) if demo.city else None
    city_name = city.name if city else demo.city
    return service.cache_key(demo.query, city_name, source_name)


async def warm_up(app: Any, queries: tuple[DemoQuery, ...] = DEMO_QUERIES,
                  limit: int = 50, enrich_top: int = ENRICH_TOP,
                  pin: bool = True) -> list[WarmResult]:
    """Collect the demo answers, enrich them, and (unless told not to) pin them.

    The search always bypasses the cache: a warm-up that silently read
    yesterday's cache entry back would "refresh" the demo with nothing
    new and no one would notice. `pin=False` is the review step
    (`--no-pin`): collect and print, decide later, never write
    `is_pinned`.

    A query that degrades or comes back with no suppliers is not
    pinned - the old pinned entry, if there is one, is left exactly as
    it was. The empty answer that was just fetched does go into the
    ordinary (unpinned) cache, so a human can inspect why it failed,
    but it is never pinned over a good earlier answer.
    """
    service = app.state.service
    store = app.state.store
    results: list[WarmResult] = []

    for demo in queries:
        result = WarmResult(query=demo.query, city=demo.city)
        outcome = await service.search(
            demo.query, demo.city, "127.0.0.1",
            owner_token=os_environ_owner_token(), source=demo.source, limit=limit,
            bypass_cache=True,
        )
        if outcome.degraded or not outcome.suppliers:
            result.skip_reason = outcome.reason or "пустая выдача"
            log.warning("not pinning %s / %s: %s", demo.query, demo.city, result.skip_reason)
            results.append(result)
            continue

        result.suppliers = len(outcome.suppliers)
        rows = [r.to_row() for r in outcome.suppliers[:enrich_top]]
        await _enrich(app, rows)
        result.with_phone = _count_with_phone(store, rows)
        why = await _why(app, rows)
        result.why_text = why
        result.why_lines = len(why)

        key = outcome.cache_key or resolved_cache_key(service, demo)
        if why:
            # The lines must actually be WRITTEN before anything can pin
            # them: cache_pin() only flips a flag on a row that is
            # already there. Without this call the key never existed and
            # --pin-only would later find nothing under ":why" to pin -
            # exactly the silent-empty-pin failure this module exists to
            # prevent, just moved one step earlier.
            service.cache_why_contact(key, why)
        if pin:
            store.cache_pin(key)
            if why:
                store.cache_pin(f"{key}:why")
            result.pinned = True
        results.append(result)
        log.info("%s %s / %s: %s suppliers, %s with phone, %s lines",
                 "pinned" if pin else "collected", demo.query, demo.city,
                 result.suppliers, result.with_phone, result.why_lines)

    return results


async def pin_only(app: Any, queries: tuple[DemoQuery, ...]) -> list[WarmResult]:
    """Pin whatever is already in the cache for these queries. No network, no LLM.

    This is the second half of the review workflow: @security reads the
    full warm-up output from `--no-pin`, decides a line is fit to show
    a reviewer for three weeks, and only then is it pinned - by key,
    from the cache that is already there.

    A query is pinned only if BOTH halves of its answer are present and
    non-empty: the supplier list, and the `:why` lines. Either one
    missing or empty means the query is skipped, not pinned, and the
    run as a whole is reported as incomplete.
    """
    service = app.state.service
    store = app.state.store
    results: list[WarmResult] = []

    for demo in queries:
        result = WarmResult(query=demo.query, city=demo.city)
        key = resolved_cache_key(service, demo)

        entry = store.cache_get(key)
        suppliers = (entry.get("payload") or {}).get("suppliers") if entry else None
        if not entry or not suppliers:
            result.skip_reason = "в кэше нет записи поставщиков (протухла или не прогревалась)"
            results.append(result)
            continue

        why_entry = store.cache_get(f"{key}:why")
        why_payload = why_entry.get("payload") if why_entry else None
        if not why_entry or not why_payload:
            result.skip_reason = "в кэше нет строк «почему связаться»"
            results.append(result)
            continue

        result.suppliers = len(suppliers)
        result.with_phone = sum(1 for s in suppliers if s.get("phone"))
        result.why_text = {str(k): str(v) for k, v in why_payload.items()}
        result.why_lines = len(result.why_text)

        store.cache_pin(key)
        store.cache_pin(f"{key}:why")
        result.pinned = True
        results.append(result)
        log.info("pinned %s / %s from the existing cache: %s suppliers, %s lines",
                 demo.query, demo.city, result.suppliers, result.why_lines)

    return results


def os_environ_owner_token() -> str | None:
    """The owner token, if the environment has one.

    The warm-up spends the budget of the owner, so the daily limit of
    the server is not touched by it.
    """
    import os

    token = os.getenv("OWNER_TOKEN", "").strip()
    return token or None


def _count_with_phone(store: Any, rows: list[dict[str, Any]]) -> int:
    """How many of these rows have a phone after enrichment.

    The same merge the search endpoint does at read time: the source
    row of satu.kz carries the product, not the contact, so the phone
    the reviewer sees comes from what was read off the supplier's own
    site, not from the row alone.
    """
    from .main import _with_stored_phone

    supplier_ids = [r.get("supplier_id", "") for r in rows if r.get("supplier_id")]
    contacts = store.contacts_for_suppliers(supplier_ids)
    merged = [_with_stored_phone(r, contacts.get(r.get("supplier_id", ""), [])) for r in rows]
    return sum(1 for r in merged if r.get("phone"))


async def _enrich(app: Any, rows: list[dict[str, Any]]) -> int:
    """Read the sites of the top suppliers, the way the endpoint does.

    The contacts go into the store, and from there into the row of the
    search: the phone of the supplier is what a reader sees.
    """
    from .enrichment import read_supplier_site
    from .main import robots_markers_for

    store = app.state.store
    provider = app.state.llm
    cards: dict[str, tuple[str, str]] = {}
    found = 0

    for row in rows:
        supplier_id = row.get("supplier_id", "")
        site = row.get("website")
        if not supplier_id or not site:
            continue
        try:
            contacts, facts, _html = await read_supplier_site(
                site, provider, row.get("name") or supplier_id,
                cards=cards, markers=robots_markers_for(site),
            )
        except Exception as exc:  # noqa: BLE001 - one supplier is not a blocker
            log.warning("prewarm: %s failed: %s", supplier_id, exc)
            continue
        for contact in contacts:
            store.upsert_contact({
                "contact_id": f"{supplier_id}:{contact.kind}:{contact.value}",
                "supplier_id": supplier_id,
                **contact.to_row(),
            })
        for fact in facts:
            store.upsert_fact(fact.to_row(supplier_id))
        found += len(contacts)

    return found


async def _why(app: Any, rows: list[dict[str, Any]]) -> dict[str, str]:
    """The lines of the model, the way the search does it."""
    from .main import _why_contact_for

    if not rows:
        return {}
    try:
        return await _why_contact_for(rows, _WarmRequest(os_environ_owner_token()))
    except Exception as exc:  # noqa: BLE001 - the warm-up is not a blocker
        log.warning("prewarm: the model failed: %s", exc)
        return {}


class _WarmRequest:
    """The smallest request the client ip and the owner token need.

    The warm-up runs inside the container, so there is no peer and no
    header. The owner token goes in, so the warm-up spends the budget of
    the owner and not the limit of the server.
    """

    def __init__(self, owner_token: str | None = None) -> None:
        self.client = None
        self.headers: dict = {}
        if owner_token:
            self.headers["authorization"] = f"Bearer {owner_token}"


__all__ = ["warm_up", "pin_only", "WarmResult", "resolved_cache_key", "ENRICH_TOP"]
