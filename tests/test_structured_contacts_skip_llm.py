# Copyright (c) 2026 Daniil Apukhtin. Provided for evaluation purposes only. All rights reserved. See LICENSE.
"""verify_contacts() must not spend an LLM call on structured contacts.

@product's rule after @devops measured the LLM budget: phone/email read
straight from a page's own JSON-LD are a fact the source states about
itself, not a regex guess - there is nothing to verify, and every call
spent on them was wasted budget. Before this, `--no-pin` over 7 demo
queries burned 70-80 LLM calls; the fix brings that down to ~7 (one per
query, for "почему связаться" only).
"""

from __future__ import annotations

import asyncio

from app.enrichment import Contact, verify_contacts


class _CountingProvider:
    def __init__(self) -> None:
        self.calls = 0

    async def summarize(self, prompt: str, slot=None) -> str:
        self.calls += 1
        if slot is not None:
            slot()
        return "[]"


def test_all_structured_contacts_skip_the_llm_call_entirely() -> None:
    provider = _CountingProvider()
    contacts = [
        Contact(kind="phone", value="+7 777 000 00 00", source_url="https://satu.kz/x",
                structured=True, verified=True, confidence=1.0),
        Contact(kind="email", value="a@b.kz", source_url="https://satu.kz/x",
                structured=True, verified=True, confidence=1.0),
    ]
    result = asyncio.run(verify_contacts(contacts, provider, "Поставщик"))
    assert provider.calls == 0
    assert result is contacts
    assert all(c.verified for c in result)


def test_a_mix_sends_only_the_unstructured_candidates() -> None:
    sent: list[str] = []

    class _RecordingProvider:
        async def summarize(self, prompt: str, slot=None) -> str:
            sent.append(prompt)
            if slot is not None:
                slot()
            return "[]"

    contacts = [
        Contact(kind="phone", value="+7 777 000 00 00", source_url="https://satu.kz/x",
                structured=True, verified=True, confidence=1.0),
        Contact(kind="whatsapp", value="https://wa.me/77770000000", source_url="https://satu.kz/x"),
    ]
    asyncio.run(verify_contacts(contacts, _RecordingProvider(), "Поставщик"))
    assert len(sent) == 1
    assert "+7 777 000 00 00" not in sent[0]
    assert "wa.me" in sent[0]


def test_no_candidates_at_all_skips_the_call_as_before() -> None:
    provider = _CountingProvider()
    result = asyncio.run(verify_contacts([], provider, "Поставщик"))
    assert provider.calls == 0
    assert result == []
