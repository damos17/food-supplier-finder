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

    lines = parse_why_contact(raw, top)
    if lines or _is_json_answer(raw):
        # Either the lines are there, or the answer was JSON and simply
        # had nothing in it. A model that answered with an empty array
        # answered - there is nothing to ask again.
        return lines

    # The answer came but it was not the JSON the prompt asked for. The
    # reasoning models sometimes wrap the array in prose or in a code
    # fence. One more question with the format spelled out solves it.
    # A refusal to answer - no budget, no slot - is not retried: the
    # second attempt would cost a call and fail the same way.
    if not _worth_a_retry(raw):
        return {}

    log.info("why_contact: answer was not JSON, asking once more")
    try:
        raw = await provider.summarize(_strict_prompt(prompt))
    except Exception as exc:  # noqa: BLE001 - the line is optional
        log.warning("why_contact retry failed: %s", type(exc).__name__)
        return {}

    return parse_why_contact(raw, top)


def _is_json_answer(raw: str | None) -> bool:
    """Whether the answer is the JSON the prompt asked for.

    An empty array is a valid answer: the model had nothing to say about
    these suppliers, and asking again would cost a call for nothing.
    """
    if not raw:
        return False
    text = raw.strip()
    start = text.find("[")
    end = text.rfind("]")
    if start == -1 or end == -1 or end < start:
        return False
    try:
        json.loads(text[start:end + 1])
    except (ValueError, json.JSONDecodeError):
        return False
    return True


def _worth_a_retry(raw: str) -> bool:
    """Whether the answer looks like a mistake in the format.

    A refusal or an empty answer is not worth another call: the model
    said what it meant. An answer with content that is not the JSON we
    asked for is.
    """
    text = raw.strip()
    if not text:
        return False
    lowered = text.lower()
    refusal = ("не могу", "не могу выполнить", "i cannot", "i can't", "unable to")
    return not any(mark in lowered for mark in refusal)


def _strict_prompt(prompt: str) -> str:
    """The same question, with the format spelled out again."""
    return (
        prompt
        + "\n\nОтветь ТОЛЬКО массивом JSON, без текста до и после, без тройных "
        "кавычек: [{\"supplier_id\": \"...\", \"why_contact\": \"...\"}].\n"
    )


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
