# Copyright (c) 2026 Daniil Apukhtin. Provided for evaluation purposes only. All rights reserved. See LICENSE.
"""Tests for the sources that are registered.

satu.kz was added as a second catalog source, not as a replacement for
satom: satom stays in the code and in the panel. The choice between the
sources, the geography and everything else the brief fixes is the
customer's decision, so the code keeps both and the settings switch them
independently.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

ROOT = Path(__file__).resolve().parent.parent


def _env_example() -> dict[str, str]:
    values: dict[str, str] = {}
    for line in (ROOT / ".env.example").read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        values[key.strip()] = value.strip()
    return values


# --- both sources exist ----------------------------------------------------
def test_the_satom_adapter_is_still_there():
    """satom was not removed: it stays as a source of its own."""
    assert (ROOT / "app/adapters/satom.py").exists()


def test_the_satu_adapter_is_there():
    assert (ROOT / "app/adapters/satu.py").exists()


def test_both_catalog_adapters_are_registered():
    from app.main import app

    source = (ROOT / "app/main.py").read_text(encoding="utf-8")
    assert "SatomAdapter" in source
    assert "SatuAdapter" in source
    assert "SATOM_MODE" in source
    assert "SATU_MODE" in source


def test_the_source_panel_shows_both_catalogs():
    from fastapi.testclient import TestClient
    from app.main import app

    with TestClient(app) as client:
        names = {s["name"] for s in client.get("/api/sources").json()["sources"]}
    assert "satom" in names
    assert "satu" in names


def test_the_two_sources_are_switched_independently():
    """One setting per source: either can be on without the other."""
    values = _env_example()
    assert "SATOM_MODE" in values
    assert "SATU_MODE" in values


def test_neither_catalog_is_live_by_default():
    """The demo runs on fixtures until the server says otherwise."""
    values = _env_example()
    assert values["SATOM_MODE"] == "fixture"
    assert values["SATU_MODE"] == "fixture"


# --- the readme does not claim a replacement that did not happen -----------
def test_the_readme_does_not_say_satu_replaces_satom():
    readme = (ROOT / "README.md").read_text(encoding="utf-8").lower()
    assert "почему satu.kz, а не satom" not in readme, (
        "the readme claims satu.kz replaced satom, but both are registered"
    )


def test_the_readme_says_both_stay():
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    assert "satom" in readme and "satu.kz" in readme
    assert "заменяет другой" in readme or "не заменяет" in readme, (
        "the readme must say that neither source replaces the other"
    )


def test_the_readme_names_who_decided():
    """A change to the brief is the customer's decision, and it says so."""
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    assert "согласуется с заказчиком" in readme
