# Copyright (c) 2026 Daniil Apukhtin. Provided for evaluation purposes only. All rights reserved. See LICENSE.
"""The "why contact" line: written by the LLM, for the top results only.

The rules that keep this honest:

* only the top N suppliers get a line; the rest get null;
* the prompt is built from the fields that really arrived, so the model has
  nothing to invent from;
* a provider failure leaves the line null - it never breaks the search;
* the line is cut to the agreed length.

The model may not see the whole page: the facts are already extracted and
verified, and the prompt carries only those.
"""

from __future__ import annotations

import json
import logging
from typing import Any

from .scoring import build_why_contact_prompt

log = logging.getLogger(__name__)

# How many suppliers get a line. The rest stay null: an LLM line for every
# row in a long list is neither affordable nor useful.
WHY_CONTACT_TOP_N = 10


async def build_why_contact(
    suppliers: list[dict[str, Any]],
    provider,
    top_n: int = WHY_CONTACT_TOP_N,
) -> dict[str, str]:
    """The "why contact" lines, keyed by supplier id.

    Returns an empty mapping when the provider is unavailable or the answer
    cannot be parsed. The caller treats a missing line as "no line".
    """
    if not suppliers or provider is None:
        return {}

    top = suppliers[:top_n]
    if not top:
        return {}

    prompt = build_why_contact_prompt(top)
    try:
        raw = await provider.summarize(prompt)
    except Exception as exc:  # noqa: BLE001 - the line is optional
        log.warning("why_contact failed: %s", type(exc).__name__)
        return {}

    return parse_why_contact(raw, top)


def parse_why_contact(
    raw: str | None,
    suppliers: list[dict[str, Any]],
) -> dict[str, str]:
    """Parse the model's answer into {supplier_id: line}.

    Only ids that are actually in the list are accepted, so the model cannot
    invent a supplier. An answer that is not a JSON array yields nothing.
    """
    if not raw:
        return {}

    try:
        payload = json.loads(raw[raw.find("["):raw.rfind("]") + 1])
    except (ValueError, json.JSONDecodeError):
        log.warning("why_contact: response was not JSON")
        return {}
    if not isinstance(payload, list):
        return {}

    by_id = {s.get("supplier_id", ""): s for s in suppliers}
    out: dict[str, str] = {}
    for item in payload:
        if not isinstance(item, dict):
            continue
        supplier_id = str(item.get("supplier_id", "")).strip()
        text = item.get("why_contact")
        if not supplier_id or supplier_id not in by_id:
            continue
        if not isinstance(text, str):
            continue
        cleaned = " ".join(text.split())
        if cleaned:
            out[supplier_id] = cleaned
    return out


__all__ = ["WHY_CONTACT_TOP_N", "build_why_contact", "parse_why_contact"]
