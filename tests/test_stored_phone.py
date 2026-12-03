# Copyright (c) 2026 Daniil Apukhtin. Provided for evaluation purposes only. All rights reserved. See LICENSE.
"""The phone of a supplier has to reach the table of the search.

The contacts are read from the supplier's own site during the enrichment
and stored in the database. The row of the source does not carry a phone
for satu.kz - the page carries the product, not the contact - so the
search has to take the phone from the stored contacts. Without it the
demo shows a column of dashes although the phone is in the database.
"""
from __future__ import annotations

from typing import Any

from app.main import _with_stored_phone


def _contact(kind: str, value: str, verified: int = 0, confidence: float = 0.5) -> dict:
    return {"kind": kind, "value": value, "verified": verified,
            "confidence": confidence, "source_url": "https://example.invalid/"}


def test_the_phone_of_the_contacts_goes_into_the_row() -> None:
    row = {"supplier_id": "satu:1", "name": "Поставщик", "phone": None}
    out = _with_stored_phone(row, [_contact("phone", "+7 (777) 385-25-78")])
    assert out["phone"] == "+7 (777) 385-25-78"


def test_a_row_with_a_phone_keeps_it() -> None:
    row = {"supplier_id": "satu:1", "phone": "+7 (700) 000-00-00"}
    out = _with_stored_phone(row, [_contact("phone", "+7 (777) 385-25-78")])
    assert out["phone"] == "+7 (700) 000-00-00"


def test_without_contacts_the_row_stays_as_it_is() -> None:
    row: dict[str, Any] = {"supplier_id": "satu:1", "phone": None}
    out = _with_stored_phone(row, [])
    assert out["phone"] is None
    assert out["supplier_id"] == "satu:1"


def test_a_website_contact_is_not_a_phone() -> None:
    row = {"supplier_id": "satu:1", "phone": None}
    out = _with_stored_phone(row, [_contact("website", "https://example.invalid/")])
    assert out["phone"] is None


def test_the_verified_contact_wins() -> None:
    row = {"supplier_id": "satu:1", "phone": None}
    contacts = [
        _contact("phone", "+7 (777) 111-11-11", verified=0, confidence=0.9),
        _contact("phone", "+7 (777) 222-22-22", verified=1, confidence=0.6),
    ]
    out = _with_stored_phone(row, contacts)
    assert out["phone"] == "+7 (777) 222-22-22"
