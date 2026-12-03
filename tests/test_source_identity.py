# Copyright (c) 2026 Daniil Apukhtin. Provided for evaluation purposes only. All rights reserved. See LICENSE.
"""Tests for the source identity.

@devops found the panel could show the same source twice - "satu-live" in
the live mode and "satu" in the fixture mode - and that the front end takes
the name from the panel. A source must have one name in both modes, and
the mode is a separate thing.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.adapters.base import AdapterRegistry  # noqa: E402
from app.adapters.satu import SatuAdapter, SatuLiveAdapter  # noqa: E402
from app.adapters.satom import SatomAdapter, SatomLiveAdapter  # noqa: E402
from app.adapters.twogis import TwoGisAdapter, TwoGisLiveAdapter  # noqa: E402


# --- the identity is the same in both modes --------------------------------
def test_the_live_and_the_fixture_adapter_share_the_identity():
    assert SatuAdapter().identity() == SatuLiveAdapter().identity()
    assert SatomAdapter().identity() == SatomLiveAdapter().identity()
    assert TwoGisAdapter().identity() == TwoGisLiveAdapter(api_key="k").identity()


def test_the_identity_is_the_short_name():
    assert SatuAdapter().identity() == "satu"
    assert SatuLiveAdapter().identity() == "satu"


def test_the_mode_tells_the_two_apart():
    assert SatuAdapter().mode == "fixture"
    assert SatuLiveAdapter().mode == "live"


def test_the_registry_name_still_carries_the_mode():
    """The name is the adapter key; the identity is what the panel shows."""
    assert SatuLiveAdapter().name == "satu-live"
    assert SatuLiveAdapter().identity() == "satu"


# --- one adapter per source ------------------------------------------------
def test_the_registry_replaces_the_adapter_of_the_same_source():
    registry = AdapterRegistry()
    registry.register(SatuAdapter())
    registry.register_source(SatuLiveAdapter())
    names = registry.names()
    assert names == ["satu-live"], names


def test_the_registry_keeps_different_sources_apart():
    registry = AdapterRegistry()
    registry.register_source(SatuAdapter())
    registry.register_source(SatomAdapter())
    registry.register_source(TwoGisAdapter())
    assert sorted(registry.names()) == ["2gis", "satom", "satu"]


def test_the_lookup_by_identity_finds_the_live_adapter():
    registry = AdapterRegistry()
    registry.register_source(SatuLiveAdapter())
    found = registry.get_by_identity("satu")
    assert found is not None
    assert found.mode == "live"


def test_the_lookup_by_identity_finds_the_fixture_adapter():
    registry = AdapterRegistry()
    registry.register_source(SatuAdapter())
    found = registry.get_by_identity("satu")
    assert found is not None
    assert found.mode == "fixture"


def test_the_lookup_of_an_unknown_identity_is_none():
    registry = AdapterRegistry()
    registry.register_source(SatuAdapter())
    assert registry.get_by_identity("nope") is None


# --- the panel --------------------------------------------------------------
def test_the_panel_shows_each_source_once(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    from app.main import app

    monkeypatch.setenv("DB_PATH", str(tmp_path / "panel.db"))
    monkeypatch.setenv("SATU_MODE", "live")
    monkeypatch.setenv("SATOM_MODE", "live")
    with TestClient(app) as client:
        sources = client.get("/api/sources").json()["sources"]

    names = [s["name"] for s in sources]
    assert len(names) == len(set(names)), f"the source is listed twice: {names}"
    assert "satu-live" not in names
    assert "satu" in names


def test_the_panel_carries_the_mode(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    from app.main import app

    monkeypatch.setenv("DB_PATH", str(tmp_path / "panel2.db"))
    with TestClient(app) as client:
        sources = client.get("/api/sources").json()["sources"]

    for source in sources:
        assert source["mode"] in ("fixture", "live")


# --- the records carry the identity ----------------------------------------
def test_the_records_carry_the_source_identity():
    """The source in the data is the identity, not the adapter name."""
    adapter = SatuLiveAdapter()
    record = adapter._to_record({
        "id": "123", "supplier_id": "satu:123", "name": "Поставщик",
        "category": "Мука", "product_title": "Мука пшеничная", "city": "Алматы",
        "price_from": 360, "price_currency": "KZT",
    })
    assert record.source == "satu"
    assert record.source != adapter.name


def test_the_product_travels_in_the_raw_record():
    """The product is an offer of the supplier, not a property of it."""
    adapter = SatuLiveAdapter()
    record = adapter._to_record({
        "id": "123", "supplier_id": "satu:123", "name": "Поставщик",
        "category": "Мука", "product_title": "Мука пшеничная", "city": "Алматы",
        "price_from": 360, "price_currency": "KZT",
    })
    assert record.raw["product_title"] == "Мука пшеничная"
    assert record.category == "Мука"
