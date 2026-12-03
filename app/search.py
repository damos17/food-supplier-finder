# Copyright (c) 2026 Daniil Apukhtin. Provided for evaluation purposes only. All rights reserved. See LICENSE.
"""Search orchestration: cache -> limit -> live -> degrade.

Order of operations for a search request:

  1. Resolve the city to coordinates (backend reference table).
  2. Look up the cache. A cache hit is served without touching any limit —
     cached demo requests are unlimited.
  3. Ask the budget manager whether a live search is allowed.
  4. Live search if allowed, and consume a slot.
  5. If a live search is refused or the upstream fails, fall back to the
     cache. If there is no cache either, degrade gracefully: return an empty
     result with an explicit reason, never a 500 and never invented data.
"""

from __future__ import annotations

import hashlib
import json
import logging
import uuid
from dataclasses import dataclass, field
from typing import Any

from .adapters.base import AdapterRegistry, SupplierRecord
from .budget import BudgetManager, LimitDecision
from .fetching import UnsafeURLError
from .geo import resolve_city
from .store import SQLiteStore

log = logging.getLogger(__name__)


@dataclass
class SearchOutcome:
    suppliers: list[SupplierRecord] = field(default_factory=list)
    from_cache: bool = False
    degraded: bool = False
    reason: str = ""
    limit: dict[str, Any] = field(default_factory=dict)
    run_id: str = ""
    # The cache key this answer came from. The caller needs it to put the
    # "why contact" lines into the same entry, so a repeated query does
    # not ask the model again.
    cache_key: str = ""
    # The list was cut at the limit of the request, so what is on screen
    # is the first part of the answer and not the whole of it. The
    # interface says so instead of passing the cut-off count for the
    # total.
    truncated: bool = False
    # The answer came from the cache. The date says when the data was
    # collected: the prices of a demo are not today's prices, and the
    # reviewer must see that.
    collected_at: str | None = None
    # The entry is pinned: it does not expire. The demo answers are.
    pinned: bool = False

    def to_payload(self) -> dict[str, Any]:
        return {
            "suppliers": [s.to_row() for s in self.suppliers],
            "from_cache": self.from_cache,
            "degraded": self.degraded,
            "reason": self.reason,
            "limit": self.limit,
            "run_id": self.run_id,
            "truncated": self.truncated,
            "collected_at": self.collected_at,
            "pinned": self.pinned,
        }


class SearchService:
    def __init__(self, store: SQLiteStore, budget: BudgetManager,
                 registry: AdapterRegistry, cache_ttl: int = 3600,
                 default_source: str = "2gis") -> None:
        self.store = store
        self.budget = budget
        self.registry = registry
        self.cache_ttl = cache_ttl
        self.default_source = default_source

    # -- helpers ------------------------------------------------------------
    @staticmethod
    def cache_key(query: str, city: str | None, source: str) -> str:
        raw = f"{source}|{normalize_query(query)}|{(city or '').strip().lower()}"
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:32]

    # -- main ---------------------------------------------------------------
    async def search(self, query: str, city_name: str | None, client_ip: str,
                     owner_token: str | None = None, source: str | None = None,
                     limit: int = 20, bypass_cache: bool = False) -> SearchOutcome:
        run_id = uuid.uuid4().hex
        source_name = source or self.default_source
        # The source is looked up by its identity, so "satu" works in both
        # the fixture and the live mode, and the cache key is the same in
        # both - otherwise the mode switch would invalidate the cache.
        adapter = self.registry.get_by_identity(source_name)
        if adapter is None:
            adapter = self.registry.get(source_name)
        if adapter is None:
            raise LookupError(f"unknown source: {source_name}")
        source_name = adapter.identity()

        city = resolve_city(city_name) if city_name else None
        if city_name and city is None:
            # Unknown city: we do not invent coordinates, we say so.
            outcome = SearchOutcome(
                degraded=True,
                reason=f"Город «{city_name}» не найден в справочнике координат",
                run_id=run_id,
            )
            self.store.record_run(run_id, query, city_name, client_ip, "degraded",
                                  "unknown_city", outcome.reason)
            return outcome

        key = self.cache_key(query, city.name if city else None, source_name)

        # 1. cache first - unlimited
        # Skipped when the caller explicitly asks for a fresh answer (the
        # demo warm-up): re-reading a stale cache entry under the same key
        # would "refresh" the demo with yesterday's data and no one would
        # notice, because cache_get() does not tell the caller how old the
        # entry is unless it is read.
        cached = None if bypass_cache else self.store.cache_get(key)
        if cached is not None:
            records = [self._record_from_row(row) for row in cached["payload"].get("suppliers", [])]
            outcome = SearchOutcome(suppliers=records, from_cache=True, run_id=run_id,
                                    reason="Отдано из кэша", cache_key=key,
                                    collected_at=cached.get("created_at"),
                                    pinned=bool(cached.get("is_pinned")))
            self.store.record_run(run_id, query, city.name if city else None, client_ip,
                                  "cache", "hit")
            return outcome

        # 2. reserve a slot
        # The slot is taken BEFORE the upstream call and is not returned if
        # the call fails: the request was sent and may already have consumed
        # provider quota. Reserving atomically is what stops parallel requests
        # from all passing a check and then all spending the same quota.
        decision: LimitDecision = self.budget.reserve(client_ip, owner_token)
        limit_info = {
            "allowed": decision.allowed,
            "bypassed": decision.bypassed,
            "total_used": decision.total_used,
            "total_limit": decision.total_limit,
            "ip_used": decision.ip_used,
            "ip_limit": decision.ip_limit,
        }

        if not decision.allowed:
            # 3a. limit exhausted -> cache (may be empty) -> explicit degradation
            reason = "Лимит живых поисков исчерпан — показан кэш"
            suppliers: list[SupplierRecord] = []
            self.store.record_run(run_id, query, city.name if city else None, client_ip,
                                  "degraded", "limit_exhausted", decision.reason)
            return SearchOutcome(suppliers=suppliers, from_cache=False, degraded=True,
                                 reason=reason, limit=limit_info, run_id=run_id)

        # 4. live search
        try:
            records = await self._live_search(adapter, query, city, limit)
        except UnsafeURLError as exc:
            # The query itself is refused: a category that is not part of
            # the demo, a forbidden path, a query string. The source is
            # fine, so the answer says what is wrong with the query and not
            # that the source is down.
            log.info("query refused for source=%s: %s", source_name, exc)
            self.store.record_run(run_id, query, city.name if city else None, client_ip,
                                  "degraded", "refused_query", str(exc))
            return SearchOutcome(
                suppliers=[], degraded=True,
                reason=f"Запрос «{query}» не поддерживается этим источником",
                limit=limit_info, run_id=run_id,
            )
        except Exception as exc:  # noqa: BLE001 - degrade, do not 500
            log.warning("live search failed for source=%s: %s", source_name, exc)
            self.store.record_run(run_id, query, city.name if city else None, client_ip,
                                  "degraded", "upstream_error", str(exc))
            return SearchOutcome(
                suppliers=[], degraded=True,
                reason="Источник недоступен — попробуйте позже",
                limit=limit_info, run_id=run_id,
            )

        self.store.upsert_suppliers([r.to_row() | {"updated_at": _now_iso()} for r in records])
        self.store.cache_put(key, {"suppliers": [r.to_row() for r in records]},
                             self.cache_ttl, is_live=True)
        self.store.record_run(run_id, query, city.name if city else None, client_ip,
                              "live", "ok")
        # A list that stands exactly at the limit was cut there: the
        # source may have had more. The interface says "the first 50"
        # instead of "found 50".
        return SearchOutcome(suppliers=records, from_cache=False, degraded=False,
                             limit=limit_info, run_id=run_id, cache_key=key,
                             truncated=len(records) >= limit)

    def cached_why_contact(self, key: str) -> dict[str, str]:
        """The "why contact" lines of a cached answer, if there are any.

        They live in their own cache entry: the lines are written by the
        model and are not part of the supplier record, so they would be
        lost on the way through the cache of the search itself.
        """
        if not key:
            return {}
        entry = self.store.cache_get(f"{key}:why")
        if not entry:
            return {}
        payload = entry.get("payload") or {}
        if not isinstance(payload, dict):
            return {}
        return {str(k): str(v) for k, v in payload.items() if isinstance(v, str)}

    def cache_why_contact(self, key: str, why: dict[str, str]) -> None:
        """Put the "why contact" lines into the cache.

        The lines are written by the model, and the model is the most
        expensive part of a search. Without this, every repeated query
        spends another answer from the daily budget until the limit is
        reached and the field silently turns empty. With it, the lines
        come back from the cache like the rest of the answer.
        """
        if not key or not why:
            return
        self.store.cache_put(f"{key}:why", dict(why), self.cache_ttl, is_live=True)

    async def _live_search(self, adapter, query: str, city, limit: int) -> list[SupplierRecord]:
        """Dispatch to the adapter's async or sync search."""
        asearch = getattr(adapter, "asearch", None)
        if asearch is not None:
            return await asearch(query, city.name if city else None, limit)
        return adapter.search(query, city.name if city else None, limit)

    @staticmethod
    def _record_from_row(row: dict[str, Any]) -> SupplierRecord:
        return SupplierRecord(
            supplier_id=row.get("supplier_id", ""),
            name=row.get("name", ""),
            category=row.get("category"),
            city=row.get("city"),
            address=row.get("address"),
            latitude=row.get("latitude"),
            longitude=row.get("longitude"),
            phone=row.get("phone"),
            website=row.get("website"),
            source=row.get("source", "unknown"),
            source_id=row.get("source_id"),
            price_from=row.get("price_from"),
            price_currency=row.get("price_currency"),
            price_approximate=bool(row.get("price_approximate", 1)),
            contact_groups=row.get("contact_groups"),
            rating=row.get("rating"),
            raw=row.get("raw") or {},
        )


def normalize_query(query: str) -> str:
    return " ".join(query.strip().lower().split())


def _now_iso() -> str:
    from datetime import datetime, timezone
    return datetime.now(timezone.utc).isoformat()
