# Copyright (c) 2026 Daniil Apukhtin. Provided for evaluation purposes only. All rights reserved. See LICENSE.
"""Turning a page into the text a regex can work on.

The raw HTML is not text. Its `<script>` blocks carry JSON-LD and the
state of the page, and a regex over them finds words that the page does
not show to a reader: a delivery term in the middle of a JSON structure,
a region name inside a template.

So the script and style blocks go first, then the tags, and only what is
left is text.
"""

from __future__ import annotations

import re

# The blocks that hold code, not words. Both are removed with their
# content: the code inside is not something a reader sees on the page.
_SCRIPT_RE = re.compile(r"(?is)<(script|style)\b[^>]*>.*?</\1\s*>")
# A block that is never closed would swallow the rest of the page.
_SCRIPT_OPEN_RE = re.compile(r"(?is)<(script|style)\b[^>]*>.*")
# The tags themselves. A tag may hold a closing slash.
_TAG_RE = re.compile(r"(?s)<[^>]+>")
# The entities that carry a meaning in the text.
_ENTITIES = {
    "&nbsp;": " ",
    "&amp;": "&",
    "&lt;": "<",
    "&gt;": ">",
    "&quot;": '"',
    "&apos;": "'",
    "&#39;": "'",
    "&laquo;": "«",
    "&raquo;": "»",
    "&ndash;": "-",
    "&mdash;": "-",
    "&hellip;": "...",
    "&rsquo;": "'",
    "&lsquo;": "'",
    "&ldquo;": '"',
    "&rdquo;": '"',
}
_ENTITY_RE = re.compile(r"&[a-zA-Z#0-9]+;")


def strip_code(html: str) -> str:
    """Remove the script and style blocks with their content."""
    if not html:
        return ""
    text = _SCRIPT_RE.sub(" ", html)
    # An unclosed block would take the rest of the page with it.
    text = _SCRIPT_OPEN_RE.sub(" ", text)
    return text


def unescape_entities(text: str) -> str:
    """The few entities that carry a meaning in the text."""
    if not text:
        return ""
    for entity, replacement in _ENTITIES.items():
        text = text.replace(entity, replacement)
    # What is left is a number or an unknown name - drop it.
    return _ENTITY_RE.sub(" ", text)


_JSON_LD_RE = re.compile(
    r'<script[^>]*type=["\']application/ld\+json["\'][^>]*>(.*?)</script>',
    re.DOTALL | re.IGNORECASE,
)


def json_ld(html: str) -> list[dict]:
    """The structured data of the page.

    This is not noise: the schema.org block of a supplier's card holds the
    telephone, the email and the address. It is parsed as data, and not
    read as text - a regular expression over it would find the words of
    the JSON, not the values.
    """
    import json

    out: list[dict] = []
    for block in _JSON_LD_RE.findall(html or ""):
        try:
            data = json.loads(block.strip())
        except (ValueError, json.JSONDecodeError):
            continue
        if isinstance(data, dict):
            out.append(data)
        elif isinstance(data, list):
            out.extend(item for item in data if isinstance(item, dict))
    return out


def html_to_text(html: str) -> str:
    """The text a reader sees on the page.

    The script and style blocks go first: their content is code, and a
    regex over it finds things the page does not say.
    """
    if not html:
        return ""
    text = strip_code(html)
    text = _TAG_RE.sub(" ", text)
    text = unescape_entities(text)
    return " ".join(text.split())


__all__ = [
    "html_to_text", "strip_code", "unescape_entities", "json_ld",
]
