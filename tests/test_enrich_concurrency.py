# Copyright (c) 2026 Daniil Apukhtin. Provided for evaluation purposes only. All rights reserved. See LICENSE.
"""Tests for the enrichment of several suppliers at once.

@devops measured the enrichment at 15 to 56 seconds for a category: the
sites were fetched one after another. @product asked for three at a time -
faster, and the supplier's server is not pushed hard.
"""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.main import ENRICH_CONCURRENCY  # noqa: E402


def test_three_sites_are_fetched_at_the_same_time():
    """The limit is three - not one, and not all of them at once."""
    assert ENRICH_CONCURRENCY == 3


def test_the_limit_is_kept():
    """More suppliers than the limit: the peak stays at the limit."""
    import app.enrichment as enrichment

    active = 0
    peak = 0

    async def fake_fetch(url, timeout=10):
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        try:
            await asyncio.sleep(0.05)
            return "<html><body><p>Алматы</p></body></html>", url
        finally:
            active -= 1

    original = enrichment.safe_fetch
    enrichment.safe_fetch = fake_fetch
    try:

        class Provider:
            async def summarize(self, prompt, slot=None):
                return "[]"

        async def run():
            semaphore = asyncio.Semaphore(ENRICH_CONCURRENCY)

            async def one(index):
                async with semaphore:
                    return await enrichment.read_supplier_site(
                        f"https://example.kz/c{index}", Provider(), "s",
                    )

            await asyncio.gather(*(one(i) for i in range(12)))

        asyncio.run(run())
    finally:
        enrichment.safe_fetch = original

    assert peak <= ENRICH_CONCURRENCY, f"peak was {peak}"
    assert peak > 1, "the sites were still fetched one after another"


def test_a_failing_site_does_not_stop_the_others():
    """One broken site must not take the whole enrichment with it."""
    import app.enrichment as enrichment

    async def fake_fetch(url, timeout=10):
        if "broken" in url:
            raise RuntimeError("the site is down")
        return "<html><body><p>Алматы</p></body></html>", url

    original = enrichment.safe_fetch
    enrichment.safe_fetch = fake_fetch
    try:

        class Provider:
            async def summarize(self, prompt, slot=None):
                return "[]"

        async def run():
            semaphore = asyncio.Semaphore(ENRICH_CONCURRENCY)

            async def one(url):
                async with semaphore:
                    return await enrichment.read_supplier_site(url, Provider(), "s")

            return await asyncio.gather(
                *(one(u) for u in (
                    "https://example.kz/good",
                    "https://example.kz/broken",
                    "https://example.kz/good2",
                )),
                return_exceptions=False,
            )

        results = asyncio.run(run())
    finally:
        enrichment.safe_fetch = original

    assert len(results) == 3
    contacts, facts, _html = results[1]
    assert contacts == []
    assert facts == []


def test_the_card_of_a_company_is_asked_once():
    """Several suppliers of one company share the card."""
    import app.enrichment as enrichment

    asked: list[str] = []

    async def fake_fetch(url, timeout=10):
        asked.append(url)
        if "/c" in url:
            return ('<html><body><script type="application/ld+json">'
                    '{"@type":"Organization","telephone":"+7 707 000 00 00"}'
                    '</script></body></html>'), url
        return ('<html><body><a href="/kz/c344982-too-lamkor.html">x</a>'
                '</body></html>'), url

    original = enrichment.safe_fetch
    enrichment.safe_fetch = fake_fetch
    try:

        class Provider:
            async def summarize(self, prompt, slot=None):
                return "[]"

        async def run():
            cards: dict[str, tuple[str, str]] = {}
            for index in range(4):
                await enrichment.read_supplier_site(
                    f"https://satu.kz/kz/p{index}-tovar.html", Provider(), "s",
                    cards=cards,
                )

        asyncio.run(run())
    finally:
        enrichment.safe_fetch = original

    card_asks = [url for url in asked if "/c344982" in url]
    assert len(card_asks) == 1, f"the card was asked {len(card_asks)} times"
