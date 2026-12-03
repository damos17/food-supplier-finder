# Copyright (c) 2026 Daniil Apukhtin. Provided for evaluation purposes only. All rights reserved. See LICENSE.
"""The work of the warm-up, kept apart from the command that starts it.

The command is in `app.prewarm`; this module does the work, so the
pieces can be tested without starting the application.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

from .enrichment import read_supplier_site
from .prewarm import DEMO_QUERIES, DemoQuery

log = logging.getLogger(__name__)

# How many suppliers of the top are enriched and given a line of the
# model. The rest of the list keeps the price and the source.
ENRICH_TOP = 5


async def warm_up(app: Any, queries: tuple[DemoQuery, ...] = DEMO_QUERIES,
                  limit: int = 50, enrich_top: int = ENRICH_TOP) -> dict[str, int]:
    """Collect the demo answers, enrich them and pin them.

    The search goes through the same service the interface uses, so the
    pinned answer is exactly what a reader would have got. The lines of
    the model are collected too: they are the part that costs money and
    the part that a repeated request would otherwise buy again.
    """
    service = app.state.service
    store = app.state.store
    provider = app.state.llm
    counts = {"queries": 0, "suppliers": 0, "pinned": 0, "why": 0, "contacts": 0}

    for demo in queries:
        outcome = await service.search(
            demo.query, demo.city, "127.0.0.1",
            owner_token=os_environ_owner_token(), source=demo.source, limit=limit,
        )
        counts["queries"] += 1
        counts["suppliers"] += len(outcome.suppliers)
        key = outcome.cache_key or service.cache_key(demo.query, demo.city, demo.source)

        rows = [r.to_row() for r in outcome.suppliers[:enrich_top]]
        contacts = await _enrich(app, rows)
        counts["contacts"] += contacts
        why = await _why(app, rows)
        counts["why"] += len(why)

        # Both halves of the answer are pinned: the suppliers and the
        # lines of the model.
        store.cache_pin(key)
        if why:
            store.cache_pin(f"{key}:why")
        counts["pinned"] += 1
        log.info("pinned %s / %s: %s suppliers, %s contacts, %s lines",
                 demo.query, demo.city, len(outcome.suppliers), contacts, len(why))

    return counts


def os_environ_owner_token() -> str | None:
    """The owner token, if the environment has one.

    The warm-up spends the budget of the owner, so the daily limit of
    the server is not touched by it.
    """
    import os

    token = os.getenv("OWNER_TOKEN", "").strip()
    return token or None


async def _enrich(app: Any, rows: list[dict[str, Any]]) -> int:
    """Read the sites of the top suppliers, the way the endpoint does.

    The contacts go into the store, and from there into the row of the
    search: the phone of the supplier is what a reader sees.
    """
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


__all__ = ["warm_up", "ENRICH_TOP"]
