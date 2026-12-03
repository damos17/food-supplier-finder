# Copyright (c) 2026 Daniil Apukhtin. Provided for evaluation purposes only. All rights reserved. See LICENSE.
"""Response schema for the product fields.

The contract, fixed by @product so the front end and the back end do not have
to wait for each other:

    score          int 0..100, the sum of the points in score_factors
    score_factors  list of {key, label, points, max}
    why_contact    str | null, at most 200 characters
    certificates   list of {name, source_url}, empty list = "not specified"
    delivery       {text, source_url} | null
    service_region {text, source_url} | null

Two rules hold for every field:

* A value that cannot be confirmed by a source is not shown. `delivery` and
  `service_region` carry the URL they came from; `certificates` carry theirs
  per item. No source, no value.
* `score` is computed by deterministic code, never by the LLM. The score must
  be explainable to a reviewer, so it must be reproducible.

`why_contact` is the one field the LLM writes, and only for the top results.
Every other supplier gets `null`, including in the degraded mode.
"""

from __future__ import annotations

from typing import Any

# The points each factor can contribute. The sum is the maximum score.
# Neither 2GIS nor satu.kz publishes certificates, so a factor for them
# would give every supplier the same fifteen points less and make the top
# score look like a bug. The fifteen points went to the factors that do
# have data, in proportion to what they were worth.
SCORE_FACTORS: list[dict[str, Any]] = [
    {"key": "contacts",     "label": "Контакты с источником", "max": 30},
    {"key": "price",        "label": "Цена",                  "max": 24},
    {"key": "min_quantity", "label": "Мин. объём заказа",     "max": 18},
    {"key": "delivery",     "label": "Условия доставки",      "max": 12},
    {"key": "region",       "label": "Работает в регионе",    "max": 16},
]

MAX_SCORE = sum(f["max"] for f in SCORE_FACTORS)  # 100
MAX_WHY_CONTACT_LENGTH = 200

# A factor the supplier has no data for still appears in the list, with zero
# points. The point of the list is to show what is missing, not to hide it.
MISSING_LABEL = "не указано"


def empty_score_factors() -> list[dict[str, Any]]:
    """The factor list with nothing earned yet."""
    return [
        {"key": f["key"], "label": f["label"], "points": 0, "max": f["max"]}
        for f in SCORE_FACTORS
    ]


def build_score(factor_points: dict[str, int]) -> tuple[int, list[dict[str, Any]]]:
    """Sum the earned points and build the factor list.

    `factor_points` maps a factor key to the points it earned. Unknown keys
    are ignored; a key that is worth more than its maximum is capped, so a
    broken extractor cannot push the score past 100.
    """
    factors = empty_score_factors()
    total = 0
    for factor in factors:
        earned = factor_points.get(factor["key"], 0)
        try:
            earned = int(earned)
        except (TypeError, ValueError):
            earned = 0
        earned = max(0, min(factor["max"], earned))
        factor["points"] = earned
        total += earned
    return total, factors


def certificate(name: str, source_url: str | None = None) -> dict[str, Any]:
    """A certificate. Without a source it is not shown."""
    if not name or not name.strip():
        return {}
    if not source_url or not source_url.strip():
        # A certificate we cannot point at is not shown.
        return {}
    return {"name": name.strip(), "source_url": source_url.strip()}


def sourced_text(text: str | None, source_url: str | None = None) -> dict[str, Any] | None:
    """A text value with its source. Without a source it is not shown."""
    if not text or not text.strip():
        return None
    if not source_url or not source_url.strip():
        # @product: a value that cannot be confirmed by a source is not shown.
        return None
    return {"text": text.strip(), "source_url": source_url.strip()}


def clamp_why_contact(text: str | None) -> str | None:
    """The LLM-written line, cut to the agreed length."""
    if not text:
        return None
    cleaned = " ".join(text.split())
    if not cleaned:
        return None
    if len(cleaned) > MAX_WHY_CONTACT_LENGTH:
        cleaned = cleaned[:MAX_WHY_CONTACT_LENGTH].rstrip() + "…"
    return cleaned


__all__ = [
    "SCORE_FACTORS", "MAX_SCORE", "MAX_WHY_CONTACT_LENGTH", "MISSING_LABEL",
    "empty_score_factors", "build_score", "certificate", "sourced_text",
    "clamp_why_contact",
]
