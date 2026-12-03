# Copyright (c) 2026 Daniil Apukhtin. Provided for evaluation purposes only. All rights reserved. See LICENSE.
"""SQLite persistence layer for the food supplier finder.

Stdlib sqlite3 only: the demo must start with zero external services.
Tables are created lazily on first connection, so the schema file below is the
single source of truth for the data model.
"""

from __future__ import annotations

import json
import sqlite3
import threading
from pathlib import Path
from typing import Any, Iterable

SCHEMA = """
CREATE TABLE IF NOT EXISTS suppliers (
    supplier_id   TEXT PRIMARY KEY,
    name          TEXT NOT NULL,
    category      TEXT,
    city          TEXT,
    address       TEXT,
    latitude      REAL,
    longitude     REAL,
    phone         TEXT,
    website       TEXT,
    source        TEXT NOT NULL,
    source_id     TEXT,
    price_from    REAL,
    price_currency TEXT,
    price_approximate INTEGER NOT NULL DEFAULT 1,
    contact_groups TEXT,
    rating        REAL,
    raw           TEXT,
    updated_at    TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS offers (
    offer_id     TEXT PRIMARY KEY,
    supplier_id  TEXT NOT NULL REFERENCES suppliers(supplier_id) ON DELETE CASCADE,
    title        TEXT NOT NULL,
    price        REAL,
    currency     TEXT,
    unit         TEXT,
    min_quantity  REAL,
    price_approximate INTEGER NOT NULL DEFAULT 1,
    source       TEXT NOT NULL,
    source_url   TEXT,
    raw          TEXT,
    updated_at   TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS notes (
    note_id      TEXT PRIMARY KEY,
    supplier_id  TEXT REFERENCES suppliers(supplier_id) ON DELETE CASCADE,
    body         TEXT NOT NULL,
    author       TEXT,
    session_id   TEXT,
    created_at   TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS contacts (
    contact_id   TEXT PRIMARY KEY,
    supplier_id  TEXT NOT NULL REFERENCES suppliers(supplier_id) ON DELETE CASCADE,
    kind         TEXT NOT NULL,
    value        TEXT NOT NULL,
    source_url   TEXT NOT NULL,
    verified     INTEGER NOT NULL DEFAULT 0,
    confidence   REAL,
    note         TEXT,
    created_at   TEXT NOT NULL
);

-- Facts read from a supplier's own site. Each row keeps the URL it came
-- from: a value without a source is not shown.
CREATE TABLE IF NOT EXISTS supplier_facts (
    fact_id     TEXT PRIMARY KEY,
    supplier_id TEXT NOT NULL REFERENCES suppliers(supplier_id) ON DELETE CASCADE,
    kind        TEXT NOT NULL,
    value       TEXT NOT NULL,
    source_url  TEXT NOT NULL,
    created_at  TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_facts_supplier ON supplier_facts(supplier_id);

CREATE TABLE IF NOT EXISTS note_counters (
    scope        TEXT NOT NULL,
    scope_value  TEXT NOT NULL,
    bucket_hour  TEXT NOT NULL,
    count        INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (scope, scope_value, bucket_hour)
);

CREATE TABLE IF NOT EXISTS cache (
    cache_key    TEXT PRIMARY KEY,
    payload      TEXT NOT NULL,
    created_at   TEXT NOT NULL,
    expires_at   TEXT NOT NULL,
    is_live      INTEGER NOT NULL DEFAULT 0,
    -- A pinned entry does not expire. It holds the demo answers: the
    -- reviewer opens the demo days later, and a TTL would send the
    -- request back to the live path, where the limits are.
    is_pinned    INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS runs (
    run_id       TEXT PRIMARY KEY,
    query        TEXT NOT NULL,
    city         TEXT,
    client_ip    TEXT,
    mode         TEXT NOT NULL,
    outcome      TEXT NOT NULL,
    detail       TEXT,
    created_at   TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS usage_counters (
    scope        TEXT NOT NULL,
    scope_value  TEXT NOT NULL,
    bucket_date  TEXT NOT NULL,
    count        INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (scope, scope_value, bucket_date)
);

CREATE INDEX IF NOT EXISTS idx_suppliers_city ON suppliers(city);
CREATE INDEX IF NOT EXISTS idx_suppliers_source ON suppliers(source);
CREATE INDEX IF NOT EXISTS idx_offers_supplier ON offers(supplier_id);
CREATE INDEX IF NOT EXISTS idx_cache_expires ON cache(expires_at);
CREATE INDEX IF NOT EXISTS idx_cache_pinned ON cache(is_pinned);
CREATE INDEX IF NOT EXISTS idx_usage_bucket ON usage_counters(bucket_date);
"""


class SQLiteStore:
    """Small persistence layer over sqlite3.

    Connections are per-thread; the demo runs single-process so a lock is
    enough. No ORM: the schema is small and explicit.
    """

    def __init__(self, path: str = "data/foodsupplier.db"):
        self.path = path
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._init_schema()

    # -- connection helpers -------------------------------------------------
    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.path, timeout=15)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA foreign_keys=ON")
        return conn

    @staticmethod
    def _to_bindable(value: Any) -> Any:
        """sqlite3 cannot bind dicts/lists: store them as JSON text."""
        if isinstance(value, (dict, list, tuple)):
            return json.dumps(value, ensure_ascii=False, default=str)
        return value

    def _init_schema(self) -> None:
        with self._lock, self._connect() as conn:
            # The migration comes first: the schema script creates the
            # index on is_pinned, and an old database has no such column
            # yet.
            self._migrate(conn)
            conn.executescript(SCHEMA)

    @staticmethod
    def _migrate(conn: sqlite3.Connection) -> None:
        """Bring an existing database up to the current schema.

        The demo database on the stand was created before the pinned
        flag existed, so a column is added here rather than in the
        schema script: CREATE TABLE IF NOT EXISTS does not touch a table
        that is already there.
        """
        columns = {row["name"] for row in conn.execute("PRAGMA table_info(cache)")}
        if not columns:
            # A fresh database: the table does not exist yet, and the
            # schema script creates it with the column.
            return
        if "is_pinned" not in columns:
            conn.execute(
                "ALTER TABLE cache ADD COLUMN is_pinned INTEGER NOT NULL DEFAULT 0"
            )
        conn.execute("CREATE INDEX IF NOT EXISTS idx_cache_pinned ON cache(is_pinned)")

    # -- suppliers ----------------------------------------------------------
    def upsert_supplier(self, supplier: dict[str, Any]) -> None:
        columns = [
            "supplier_id", "name", "category", "city", "address", "latitude",
            "longitude", "phone", "website", "source", "source_id",
            "price_from", "price_currency", "price_approximate",
            "contact_groups", "rating", "raw", "updated_at",
        ]
        # Defaults for NOT NULL columns so callers cannot break the insert by
        # forgetting a field.
        defaults = {
            "name": "Без названия",
            "source": "unknown",
            "price_approximate": 1,
            "raw": "{}",
            "updated_at": _now_iso(),
        }
        values = [
            self._to_bindable(supplier.get(col, defaults.get(col)))
            for col in columns
        ]
        placeholders = ", ".join("?" for _ in columns)
        updates = ", ".join(f"{col}=excluded.{col}" for col in columns if col != "supplier_id")
        with self._lock, self._connect() as conn:
            conn.execute(
                f"INSERT INTO suppliers ({', '.join(columns)}) VALUES ({placeholders}) "
                f"ON CONFLICT(supplier_id) DO UPDATE SET {updates}",
                values,
            )

    def upsert_suppliers(self, suppliers: Iterable[dict[str, Any]]) -> None:
        for supplier in suppliers:
            self.upsert_supplier(supplier)

    def list_suppliers(self, city: str | None = None, category: str | None = None) -> list[dict]:
        query = "SELECT * FROM suppliers"
        clauses, params = [], []
        if city:
            clauses.append("city = ?")
            params.append(city)
        if category:
            clauses.append("category = ?")
            params.append(category)
        if clauses:
            query += " WHERE " + " AND ".join(clauses)
        query += " ORDER BY name"
        with self._connect() as conn:
            return [dict(row) for row in conn.execute(query, params).fetchall()]

    def get_supplier(self, supplier_id: str) -> dict | None:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM suppliers WHERE supplier_id = ?", (supplier_id,)).fetchone()
            return dict(row) if row else None

    # -- offers -------------------------------------------------------------
    def upsert_offer(self, offer: dict[str, Any]) -> None:
        columns = [
            "offer_id", "supplier_id", "title", "price", "currency", "unit",
            "min_quantity", "price_approximate", "source", "source_url",
            "raw", "updated_at",
        ]
        values = [self._to_bindable(offer.get(col)) for col in columns]
        placeholders = ", ".join("?" for _ in columns)
        updates = ", ".join(f"{col}=excluded.{col}" for col in columns if col != "offer_id")
        with self._lock, self._connect() as conn:
            conn.execute(
                f"INSERT INTO offers ({', '.join(columns)}) VALUES ({placeholders}) "
                f"ON CONFLICT(offer_id) DO UPDATE SET {updates}",
                values,
            )

    def list_offers(self, supplier_id: str) -> list[dict]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM offers WHERE supplier_id = ? ORDER BY price IS NULL, price",
                (supplier_id,),
            ).fetchall()
            return [dict(row) for row in rows]

    # -- contacts -----------------------------------------------------------
    def upsert_contact(self, contact: dict[str, Any]) -> None:
        from datetime import datetime, timezone
        columns = [
            "contact_id", "supplier_id", "kind", "value", "source_url",
            "verified", "confidence", "note", "created_at",
        ]
        now = datetime.now(timezone.utc).isoformat()
        values = [
            contact.get(col, now if col == "created_at" else None)
            for col in columns
        ]
        placeholders = ", ".join("?" for _ in columns)
        updates = ", ".join(
            f"{col}=excluded.{col}" for col in columns if col not in ("contact_id", "created_at")
        )
        with self._lock, self._connect() as conn:
            conn.execute(
                f"INSERT INTO contacts ({', '.join(columns)}) VALUES ({placeholders}) "
                f"ON CONFLICT(contact_id) DO UPDATE SET {updates}",
                values,
            )

    def list_contacts(self, supplier_id: str) -> list[dict]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM contacts WHERE supplier_id = ? ORDER BY verified DESC, kind",
                (supplier_id,),
            ).fetchall()
            return [dict(row) for row in rows]

    def contacts_for_suppliers(self, supplier_ids: list[str]) -> dict[str, list[dict]]:
        """The contacts of several suppliers, in one query.

        The search shows a table with a phone column, and the phones live
        in this table - they were read from the supplier's own site during
        the enrichment. Reading them one supplier at a time would mean one
        query per row of the result.
        """
        if not supplier_ids:
            return {}
        unique = list(dict.fromkeys(supplier_ids))
        placeholders = ",".join("?" for _ in unique)
        with self._connect() as conn:
            rows = conn.execute(
                f"SELECT * FROM contacts WHERE supplier_id IN ({placeholders}) "
                "ORDER BY verified DESC, confidence DESC, kind",
                unique,
            ).fetchall()
        out: dict[str, list[dict]] = {}
        for row in rows:
            item = dict(row)
            out.setdefault(item["supplier_id"], []).append(item)
        return out

    # -- supplier facts -----------------------------------------------------
    def upsert_fact(self, fact: dict[str, Any]) -> None:
        """Store one fact read from a supplier's site, with its source."""
        from datetime import datetime, timezone

        columns = ["fact_id", "supplier_id", "kind", "value", "source_url", "created_at"]
        now = datetime.now(timezone.utc).isoformat()
        values = [fact.get(col, now if col == "created_at" else None) for col in columns]
        placeholders = ", ".join("?" for _ in columns)
        updates = ", ".join(
            f"{col}=excluded.{col}"
            for col in columns
            if col not in ("fact_id", "created_at")
        )
        with self._lock, self._connect() as conn:
            conn.execute(
                f"INSERT INTO supplier_facts ({', '.join(columns)}) VALUES ({placeholders}) "
                f"ON CONFLICT(fact_id) DO UPDATE SET {updates}",
                values,
            )

    def list_facts(self, supplier_id: str) -> list[dict]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT kind, value, source_url FROM supplier_facts "
                "WHERE supplier_id = ? ORDER BY kind, value",
                (supplier_id,),
            ).fetchall()
            return [dict(row) for row in rows]

    def facts_for_suppliers(self, supplier_ids: list[str]) -> dict[str, list[dict]]:
        """Facts for several suppliers at once, keyed by supplier id."""
        if not supplier_ids:
            return {}
        out: dict[str, list[dict]] = {}
        with self._connect() as conn:
            placeholders = ", ".join("?" for _ in supplier_ids)
            rows = conn.execute(
                "SELECT supplier_id, kind, value, source_url FROM supplier_facts "
                f"WHERE supplier_id IN ({placeholders}) ORDER BY kind, value",
                supplier_ids,
            ).fetchall()
        for row in rows:
            out.setdefault(row["supplier_id"], []).append({
                "kind": row["kind"],
                "value": row["value"],
                "source_url": row["source_url"],
            })
        return out

    # -- notes --------------------------------------------------------------
    def add_note(self, note_id: str, supplier_id: str | None, body: str, author: str | None,
                 session_id: str | None = None) -> dict:
        from datetime import datetime, timezone
        now = datetime.now(timezone.utc).isoformat()
        with self._lock, self._connect() as conn:
            conn.execute(
                "INSERT INTO notes (note_id, supplier_id, body, author, session_id, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT(note_id) DO UPDATE SET "
                "body=excluded.body, author=excluded.author, session_id=excluded.session_id",
                (note_id, supplier_id, body, author, session_id, now),
            )
        return {"note_id": note_id, "supplier_id": supplier_id, "body": body,
                "author": author, "session_id": session_id, "created_at": now}

    def list_notes(self, supplier_id: str, session_id: str | None = None) -> list[dict]:
        """List notes for a supplier.

        When a session id is given, only that session's notes are returned:
        notes are private to the session that wrote them.
        """
        with self._connect() as conn:
            if session_id:
                rows = conn.execute(
                    "SELECT * FROM notes WHERE supplier_id = ? AND session_id = ? "
                    "ORDER BY created_at DESC",
                    (supplier_id, session_id),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM notes WHERE supplier_id = ? ORDER BY created_at DESC",
                    (supplier_id,),
                ).fetchall()
            return [dict(row) for row in rows]

    def check_note_rate(self, session_id: str, ip: str, limit: int) -> bool:
        """Check and consume the anonymous note quota.

        Two counters: per session and per IP. The limit is the same for both
        (20/hour), so neither switching session nor switching IP opens the
        floodgates.
        """
        from datetime import datetime, timezone
        bucket = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H")
        for scope, value in (("session", session_id), ("ip", ip)):
            current = self.counter_get_hour(scope, value, bucket)
            if current >= limit:
                return False
        for scope, value in (("session", session_id), ("ip", ip)):
            self.counter_increment_hour(scope, value, bucket)
        return True

    def counter_get_hour(self, scope: str, scope_value: str, bucket: str) -> int:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT count FROM note_counters WHERE scope=? AND scope_value=? AND bucket_hour=?",
                (scope, scope_value, bucket),
            ).fetchone()
            return row["count"] if row else 0

    def counter_increment_hour(self, scope: str, scope_value: str, bucket: str) -> int:
        with self._lock, self._connect() as conn:
            conn.execute(
                "INSERT INTO note_counters (scope, scope_value, bucket_hour, count) "
                "VALUES (?, ?, ?, 1) ON CONFLICT(scope, scope_value, bucket_hour) "
                "DO UPDATE SET count = count + 1",
                (scope, scope_value, bucket),
            )
            row = conn.execute(
                "SELECT count FROM note_counters WHERE scope=? AND scope_value=? AND bucket_hour=?",
                (scope, scope_value, bucket),
            ).fetchone()
            return row["count"]

    # -- cache --------------------------------------------------------------
    def cache_get(self, cache_key: str) -> dict | None:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM cache WHERE cache_key = ?", (cache_key,)).fetchone()
            if not row:
                return None
            item = dict(row)
            # A pinned entry has no expiry. It holds the demo answers: the
            # reviewer opens the demo days later, and a TTL would send the
            # request back to the live path, where the limits are.
            if item.get("is_pinned"):
                item["payload"] = json.loads(item["payload"])
                return item
            if item["expires_at"] <= _now_iso():
                conn.execute("DELETE FROM cache WHERE cache_key = ? AND is_pinned = 0",
                             (cache_key,))
                return None
            item["payload"] = json.loads(item["payload"])
            return item

    def cache_put(self, cache_key: str, payload: Any, ttl_seconds: int, is_live: bool = False,
                  pinned: bool = False) -> None:
        from datetime import datetime, timedelta, timezone
        now = datetime.now(timezone.utc)
        expires = now + timedelta(seconds=ttl_seconds)
        with self._lock, self._connect() as conn:
            conn.execute(
                "INSERT INTO cache (cache_key, payload, created_at, expires_at, is_live, is_pinned) "
                "VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT(cache_key) DO UPDATE SET "
                "payload=excluded.payload, created_at=excluded.created_at, "
                "expires_at=excluded.expires_at, is_live=excluded.is_live, "
                # A plain re-fetch of an already-pinned demo answer must not
                # silently un-pin it: pinning only ever goes from 0 to 1
                # here, never back down. @security's review on 222335c
                # caught this before it bit anyone, see cache_pin() for the
                # only way is_pinned is meant to flip the other way.
                "is_pinned=MAX(cache.is_pinned, excluded.is_pinned)",
                (cache_key, json.dumps(payload, ensure_ascii=False), now.isoformat(),
                 expires.isoformat(), 1 if is_live else 0, 1 if pinned else 0),
            )

    def cache_pin(self, cache_key: str) -> None:
        """Pin a cache entry so it does not expire.

        The demo answers are pinned: they must survive the three weeks
        between the letter and the review.
        """
        with self._lock, self._connect() as conn:
            conn.execute("UPDATE cache SET is_pinned = 1 WHERE cache_key = ?", (cache_key,))

    def cache_is_pinned(self, cache_key: str) -> bool:
        with self._connect() as conn:
            row = conn.execute("SELECT is_pinned FROM cache WHERE cache_key = ?",
                               (cache_key,)).fetchone()
            return bool(row["is_pinned"]) if row else False

    def cache_purge_expired(self) -> int:
        """Drop the expired entries.

        The pinned ones stay: they are the demo, and they are not stale
        in the way a cache entry is.
        """
        with self._lock, self._connect() as conn:
            cur = conn.execute(
                "DELETE FROM cache WHERE expires_at <= ? AND is_pinned = 0", (_now_iso(),)
            )
            return cur.rowcount

    # -- runs ---------------------------------------------------------------
    def record_run(self, run_id: str, query: str, city: str | None, client_ip: str | None,
                   mode: str, outcome: str, detail: str | None = None) -> None:
        from datetime import datetime, timezone
        now = datetime.now(timezone.utc).isoformat()
        with self._lock, self._connect() as conn:
            conn.execute(
                "INSERT INTO runs (run_id, query, city, client_ip, mode, outcome, detail, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT(run_id) DO UPDATE SET "
                "outcome=excluded.outcome, detail=excluded.detail",
                (run_id, query, city, client_ip, mode, outcome, detail, now),
            )

    def list_runs(self, limit: int = 50) -> list[dict]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM runs ORDER BY created_at DESC LIMIT ?", (limit,)
            ).fetchall()
            return [dict(row) for row in rows]

    # -- usage counters -----------------------------------------------------
    def counter_get(self, scope: str, scope_value: str, bucket_date: str) -> int:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT count FROM usage_counters WHERE scope=? AND scope_value=? AND bucket_date=?",
                (scope, scope_value, bucket_date),
            ).fetchone()
            return row["count"] if row else 0

    def counter_increment(self, scope: str, scope_value: str, bucket_date: str, amount: int = 1) -> int:
        with self._lock, self._connect() as conn:
            conn.execute(
                "INSERT INTO usage_counters (scope, scope_value, bucket_date, count) "
                "VALUES (?, ?, ?, ?) ON CONFLICT(scope, scope_value, bucket_date) "
                "DO UPDATE SET count = count + ?",
                (scope, scope_value, bucket_date, amount, amount),
            )
            row = conn.execute(
                "SELECT count FROM usage_counters WHERE scope=? AND scope_value=? AND bucket_date=?",
                (scope, scope_value, bucket_date),
            ).fetchone()
            return row["count"]

    def counter_reset(self, scope: str, scope_value: str, bucket_date: str) -> None:
        with self._lock, self._connect() as conn:
            conn.execute(
                "DELETE FROM usage_counters WHERE scope=? AND scope_value=? AND bucket_date=?",
                (scope, scope_value, bucket_date),
            )

    def counter_reserve(
        self,
        bucket_date: str,
        limits: list[tuple[str, str, int]],
        amount: int = 1,
    ) -> bool:
        """Reserve one slot against every counter in `limits`, atomically.

        Each entry is (scope, scope_value, limit). The reservation succeeds
        only if EVERY counter is below its limit at the moment of the write.

        The check and the increment happen in one statement per counter, so
        two concurrent requests cannot both see "below the limit" and both
        proceed. SQLite serialises the writes, and `rowcount` tells us
        whether the guarded UPDATE actually matched a row.

        If any counter is exhausted the whole reservation is rolled back, so
        no slot is taken from one counter while another refuses.

        Returns True when the slot was reserved.
        """
        with self._lock, self._connect() as conn:
            # An explicit transaction: the rollback below must undo the
            # counters that were already incremented.
            conn.execute("BEGIN IMMEDIATE")
            try:
                for scope, scope_value, limit in limits:
                    # Make sure the row exists so the guarded UPDATE below
                    # has something to match.
                    conn.execute(
                        "INSERT INTO usage_counters (scope, scope_value, bucket_date, count) "
                        "VALUES (?, ?, ?, 0) ON CONFLICT(scope, scope_value, bucket_date) DO NOTHING",
                        (scope, scope_value, bucket_date),
                    )
                    cursor = conn.execute(
                        "UPDATE usage_counters SET count = count + ? "
                        "WHERE scope=? AND scope_value=? AND bucket_date=? AND count < ?",
                        (amount, scope, scope_value, bucket_date, limit),
                    )
                    if cursor.rowcount == 0:
                        conn.rollback()
                        return False
                conn.commit()
                return True
            except Exception:
                conn.rollback()
                raise


def _now_iso() -> str:
    from datetime import datetime, timezone
    return datetime.now(timezone.utc).isoformat()
