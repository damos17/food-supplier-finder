# Copyright (c) 2026 Daniil Apukhtin. Provided for evaluation purposes only. All rights reserved. See LICENSE.
"""Extract supplier facts from a supplier's own website.

The facts behind the product fields - certificates, delivery terms, the
service region and the minimum order quantity - are read from the page the
supplier published themselves, and every fact keeps the URL it came from.

Rules that keep the data honest:

* A fact is only kept when the page states it. Nothing is inferred from a
  missing field, and a value without a source is never shown.
* The patterns look for the page's own words next to the value
  ("сертификат...", "доставка...", "минимальный заказ..."), so a mention
  in a footer does not become a fact about the supplier.
* Everything scraped is untrusted input. The text is data to match against,
  never an instruction to follow.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

from .htmltext import html_to_text

# --- certificates ----------------------------------------------------------
# Certificates are named standards. Matching the standard itself is enough:
# "ISO 22000" in the text is a certificate, whether or not it is spelled out
# as "сертификат ISO 22000".
_CERT_PATTERNS = [
    (re.compile(r"\bISO[\s/]?22000\b", re.IGNORECASE), "ISO 22000"),
    (re.compile(r"\bISO[\s/]?9001\b", re.IGNORECASE), "ISO 9001"),
    (re.compile(r"\bISO[\s/]?14001\b", re.IGNORECASE), "ISO 14001"),
    (re.compile(r"\bISO[\s/]?22005\b", re.IGNORECASE), "ISO 22005"),
    (re.compile(r"\bHACCP\b", re.IGNORECASE), "HACCP"),
    (re.compile(r"\bХАССП\b", re.IGNORECASE), "ХАССП"),
    (re.compile(r"\bFSSC[\s]?22000\b", re.IGNORECASE), "FSSC 22000"),
    (re.compile(r"\bBRCGS\b", re.IGNORECASE), "BRCGS"),
    (re.compile(r"\bGMP\b", re.IGNORECASE), "GMP"),
    (re.compile(r"\bHalal\b", re.IGNORECASE), "Halal"),
    (re.compile(r"\bХаляль\b", re.IGNORECASE), "Халяль"),
]

# A certificate only counts when the page talks about certification, not when
# the standard is mentioned in passing. The word has to be close to it.
_CERT_CONTEXT_RE = re.compile(
    r"(сертифик\w*|certificat\w*|стандарт\w*|соответстви\w*\s+требован\w*|"
    r"аккредитац\w*|аудит\w*)",
    re.IGNORECASE,
)

# --- delivery --------------------------------------------------------------
_DELIVERY_RE = re.compile(
    r"(доставк\w*|delivery|доставляем|привозим)[^\n.!?]{0,160}",
    re.IGNORECASE,
)

# --- service region --------------------------------------------------------
# "Работаем по Алматы", "Поставляем в Астану и Алматинской области".
# The verb is in any case, but the name of the region has to start with a
# capital letter: without that the word "напрямую" after "доставляем" was
# read as a region.
_REGION_RE = re.compile(
    r"(?i:работаем|поставляем|доставляем|отгружаем|обслуживаем)\s+"
    r"(?i:по\s+|в\s+)?"
    r"(?P<region>[А-ЯЁ][а-яё]+(?:[\s,]+(?:и\s+)?[А-ЯЁ][а-яё]+)*"
    r"(?:\s+области)?)"
)

# --- minimum order quantity ------------------------------------------------
_MIN_QTY_RE = re.compile(
    r"(минимальн\w*\s+(?:заказ|партия|объ[её]м|сумм\w*)|"
    r"мин\.\s*(?:заказ|партия|объ[её]м)|"
    r"минимальная\s+сумма|"
    r"minimum\s+(?:order|quantity|purchase))"
    r"[^\n.!?]{0,60}?([\d\s]{1,12}(?:кг|т|л|шт|pcs|кг\.?|т\.?)?)",
    re.IGNORECASE,
)

# A region we do not recognise is not a fact. The city reference is the
# authority on what exists; this list only rejects obvious non-regions.
_NOT_A_REGION = {
    "москва", "спб", "россия", "рф", "казахстан", "снг", "мир",
    "the", "and", "наш", "ваш", "весь", "все", "любой",
}


@dataclass
class Fact:
    """One fact read from a page, with the URL it was read from."""

    kind: str  # certificate | delivery | service_region | min_quantity
    value: str
    source_url: str

    def to_row(self, supplier_id: str) -> dict[str, Any]:
        return {
            "fact_id": f"{supplier_id}:{self.kind}:{self.value[:80]}",
            "supplier_id": supplier_id,
            "kind": self.kind,
            "value": self.value,
            "source_url": self.source_url,
        }


def _clean(text: str) -> str:
    return " ".join(text.split())


def extract_certificates(text: str, source_url: str) -> list[Fact]:
    """Standards the page names as certificates."""
    if not text:
        return []

    facts: list[Fact] = []
    seen: set[str] = set()
    for pattern, name in _CERT_PATTERNS:
        if name in seen:
            continue
        for match in pattern.finditer(text):
            # The certificate word has to be nearby: a standard mentioned in
            # a list of unrelated documents is not a certificate of this
            # supplier.
            window = text[max(0, match.start() - 160):match.end() + 160]
            if not _CERT_CONTEXT_RE.search(window):
                continue
            facts.append(Fact("certificate", name, source_url))
            seen.add(name)
            break
    return facts


def extract_delivery(text: str, source_url: str) -> list[Fact]:
    """What the page says about delivery."""
    if not text:
        return []

    facts: list[Fact] = []
    for match in _DELIVERY_RE.finditer(text):
        value = _clean(match.group(0))
        # A bare mention of the word carries no information about the terms.
        if len(value) < 12:
            continue
        facts.append(Fact("delivery", value[:300], source_url))
        break
    return facts


def extract_service_region(text: str, source_url: str) -> list[Fact]:
    """The regions the page says the supplier works in."""
    if not text:
        return []

    facts: list[Fact] = []
    for match in _REGION_RE.finditer(text):
        region = _clean(match.group("region"))
        if not region or region.lower() in _NOT_A_REGION:
            continue
        if len(region) > 60:
            continue
        facts.append(Fact("service_region", region, source_url))
        break
    return facts


def extract_min_quantity(text: str, source_url: str) -> list[Fact]:
    """The minimum order the page states."""
    if not text:
        return []

    facts: list[Fact] = []
    for match in _MIN_QTY_RE.finditer(text):
        value = _clean(match.group(0))
        if len(value) < 5:
            continue
        facts.append(Fact("min_quantity", value[:160], source_url))
        break
    return facts


def extract_facts(text: str, source_url: str) -> list[Fact]:
    """Every fact the page states, each with its source.

    `text` may be the raw HTML of the page. The script and style blocks
    are removed first: they hold the JSON-LD and the state of the page,
    and a regex over them finds words the page does not show to a reader -
    a delivery term in the middle of a JSON structure, a region name
    inside a template.
    """
    text = html_to_text(text)
    facts: list[Fact] = []
    facts.extend(extract_certificates(text, source_url))
    facts.extend(extract_delivery(text, source_url))
    facts.extend(extract_service_region(text, source_url))
    facts.extend(extract_min_quantity(text, source_url))
    return facts


__all__ = [
    "Fact", "extract_facts", "extract_certificates", "extract_delivery",
    "extract_service_region", "extract_min_quantity",
]
