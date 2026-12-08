# Copyright (c) 2026 Daniil Apukhtin. Provided for evaluation purposes only. All rights reserved. See LICENSE.
"""Add the product fields to supplier payloads.

Every supplier the API returns carries the product fields, so the front end
does not have to ask for them separately. `why_contact` is the exception: it
comes from the LLM and only exists for the top results of a search, so it is
passed in and is null everywhere else.
"""

from __future__ import annotations

from typing import Any

from .scoring import build_product_fields

PRODUCT_FIELDS = (
    "score", "score_factors", "why_contact", "certificates", "delivery",
    "service_region", "website_is_source",
)


def with_product_fields(
    suppliers: list[dict[str, Any]],
    facts_by_supplier: dict[str, list[dict[str, Any]]] | None = None,
    why_by_supplier: dict[str, str] | None = None,
) -> list[dict[str, Any]]:
    """Add the product fields to every supplier row.

    The rows are copied, not mutated: the caller may still need the original.
    """
    facts_by_supplier = facts_by_supplier or {}
    why_by_supplier = why_by_supplier or {}

    enriched: list[dict[str, Any]] = []
    for supplier in suppliers:
        supplier_id = supplier.get("supplier_id", "")
        fields = build_product_fields(
            supplier,
            facts_by_supplier.get(supplier_id, []),
            why_by_supplier.get(supplier_id),
        )
        enriched.append({**supplier, **fields})
    return enriched


def product_fields_for(
    supplier: dict[str, Any],
    facts: list[dict[str, Any]] | None = None,
    why_contact: str | None = None,
) -> dict[str, Any]:
    """The product fields for one supplier."""
    return build_product_fields(supplier, facts or [], why_contact)


__all__ = ["PRODUCT_FIELDS", "with_product_fields", "product_fields_for"]
