# Copyright (c) 2026 Daniil Apukhtin. Provided for evaluation purposes only. All rights reserved. See LICENSE.
"""The demo must survive the weeks between the letter and the review.

@product: a cache with a TTL is the wrong mechanism for the demo. The
reviewer opens the link days or weeks later, a TTL sends the request
back to the live path, and there the limits are, the quota of 2GIS is
and the answer differs from day to day.

So the demo answers are pinned: they do not expire and are not purged.
The date the data was collected is shown, because the prices of a demo
are not today's prices and the reviewer must see that.
"""
from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from app.prewarm import DEMO_QUERIES, demo_query_strings
from app.store import SQLiteStore


def _store(tmp_path: Path) -> SQLiteStore:
    return SQLiteStore(str(tmp_path / "test.db"))


def test_a_pinned_entry_survives_the_expiry(tmp_path: Path) -> None:
    """The demo answer must still be there after the TTL has passed."""
    store = _store(tmp_path)
    store.cache_put("k", {"suppliers": []}, 60, is_live=True)
    store.cache_pin("k")

    # The entry is past its expiry now, the way it is after the three
    # weeks between the letter and the review.
    conn = sqlite3.connect(store.path)
    conn.execute("UPDATE cache SET expires_at = '2000-01-01T00:00:00+00:00'")
    conn.commit()
    conn.close()

    assert store.cache_get("k") is not None, "a pinned entry must not expire"


def test_an_unpinned_entry_expires(tmp_path: Path) -> None:
    """The ordinary cache of live searches keeps its TTL."""
    store = _store(tmp_path)
    store.cache_put("k", {"suppliers": []}, 60, is_live=True)

    conn = sqlite3.connect(store.path)
    conn.execute("UPDATE cache SET expires_at = '2000-01-01T00:00:00+00:00'")
    conn.commit()
    conn.close()

    assert store.cache_get("k") is None, "an unpinned entry must expire"


def test_the_purge_leaves_the_pinned_entries(tmp_path: Path) -> None:
    store = _store(tmp_path)
    store.cache_put("demo", {"suppliers": []}, 60, is_live=True)
    store.cache_put("live", {"suppliers": []}, 60, is_live=True)
    store.cache_pin("demo")

    conn = sqlite3.connect(store.path)
    conn.execute("UPDATE cache SET expires_at = '2000-01-01T00:00:00+00:00'")
    conn.commit()
    conn.close()

    store.cache_purge_expired()
    assert store.cache_get("live") is None
    assert store.cache_get("demo") is not None


def test_the_pinned_flag_is_told_by_the_store(tmp_path: Path) -> None:
    store = _store(tmp_path)
    store.cache_put("k", {}, 60)
    assert store.cache_is_pinned("k") is False
    store.cache_pin("k")
    assert store.cache_is_pinned("k") is True


def test_an_old_database_gets_the_column(tmp_path: Path) -> None:
    """The demo database on the stand was made before the flag existed."""
    path = tmp_path / "old.db"
    conn = sqlite3.connect(path)
    conn.execute(
        "CREATE TABLE cache (cache_key TEXT PRIMARY KEY, payload TEXT NOT NULL, "
        "created_at TEXT NOT NULL, expires_at TEXT NOT NULL, "
        "is_live INTEGER NOT NULL DEFAULT 0)"
    )
    conn.execute("INSERT INTO cache VALUES ('k', '{}', '2026-01-01', '2026-01-01', 1)")
    conn.commit()
    conn.close()

    store = SQLiteStore(str(path))
    assert store.cache_is_pinned("k") is False
    # The old entry is still there and still readable.
    store.cache_pin("k")
    assert store.cache_is_pinned("k") is True


def test_the_search_tells_when_the_data_was_collected(tmp_path: Path) -> None:
    """The reader must see the day the prices were collected."""
    from app.search import SearchOutcome

    outcome = SearchOutcome(suppliers=[], collected_at="2026-12-03T10:00:00+00:00",
                            pinned=True)
    payload = outcome.to_payload()
    assert payload["collected_at"] == "2026-12-03T10:00:00+00:00"
    assert payload["pinned"] is True


# --- the list of the demo queries ------------------------------------------

def test_there_are_seven_demo_queries() -> None:
    """@product fixed the list: six categories of Almaty and one of Astana."""
    assert len(DEMO_QUERIES) == 7
    cities = [q.city for q in DEMO_QUERIES]
    assert cities.count("Алматы") == 6
    assert cities.count("Астана") == 1


def test_every_demo_query_is_a_category_of_the_demo() -> None:
    from app.adapters.satu import FOOD_SLUGS

    categories = {q.query for q in DEMO_QUERIES}
    assert categories <= set(FOOD_SLUGS), categories


def test_the_hints_and_the_warm_up_use_one_list() -> None:
    """The hints under the search field must not drift from the warm-up."""
    from app.main import demo_queries

    api = demo_queries()["queries"]
    assert len(api) == len(DEMO_QUERIES)
    for item, demo in zip(api, DEMO_QUERIES):
        assert item["query"] == demo.query
        assert item["city"] == demo.city


def test_the_hints_are_readable() -> None:
    assert demo_query_strings()[0] == "напитки — Алматы"
