# Copyright (c) 2026 Daniil Apukhtin. Provided for evaluation purposes only. All rights reserved. See LICENSE.
"""Unified source adapter interface.

Every data source (2GIS Places, supplier catalogs, LLM enrichment) implements
`SourceAdapter`. The rest of the app never talks to a concrete provider, so
adding a source means writing one class and registering it.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any


@dataclass
class SupplierRecord:
    """Normalised supplier, independent of the source it came from.

    `None` means "not specified" — never invent a value. Price fields carry
    `price_approximate` so the UI can show the "ориентировочно" badge.
    """

    supplier_id: str
    name: str
    category: str | None = None
    city: str | None = None
    address: str | None = None
    latitude: float | None = None
    longitude: float | None = None
    phone: str | None = None
    website: str | None = None
    source: str = "unknown"
    source_id: str | None = None
    price_from: float | None = None
    price_currency: str | None = None
    price_approximate: bool = True
    contact_groups: str | None = None
    rating: float | None = None
    raw: dict[str, Any] = field(default_factory=dict)

    def to_row(self) -> dict[str, Any]:
        return {
            "supplier_id": self.supplier_id,
            "name": self.name,
            "category": self.category,
            "city": self.city,
            "address": self.address,
            "latitude": self.latitude,
            "longitude": self.longitude,
            "phone": self.phone,
            "website": self.website,
            "source": self.source,
            "source_id": self.source_id,
            "price_from": self.price_from,
            "price_currency": self.price_currency,
            "price_approximate": 1 if self.price_approximate else 0,
            "contact_groups": self.contact_groups,
            "rating": self.rating,
            "raw": self.raw,
        }


class SourceAdapter(ABC):
    """Adapter contract shared by every provider."""

    name: str = "adapter"

    # Why the adapter cannot serve the requested region, if it cannot.
    # The codes are stable so the front end can show an honest text; the
    # human wording belongs to the interface, not to the back end.
    #
    #   no_regional_coverage - the source works, but it has no data for the
    #                         region this demo searches in. That is not a
    #                         technical failure and must not look like one.
    reason: str | None = None

    @abstractmethod
    def search(self, query: str, city: str | None = None, limit: int = 20) -> list[SupplierRecord]:
        """Return supplier records for a query. Must not raise on empty results."""

    @abstractmethod
    def available(self) -> bool:
        """True when the adapter can serve real (non-mock) data right now."""

    def detail(self, supplier_id: str) -> dict[str, Any] | None:
        """Extra data for one supplier (offers, contacts). Optional."""
        return None


class AdapterRegistry:
    """Registry of available adapters, keyed by name."""

    def __init__(self) -> None:
        self._adapters: dict[str, SourceAdapter] = {}

    def register(self, adapter: SourceAdapter) -> None:
        self._adapters[adapter.name] = adapter

    def get(self, name: str) -> SourceAdapter | None:
        return self._adapters.get(name)

    def names(self) -> list[str]:
        return sorted(self._adapters)

    def all(self) -> list[SourceAdapter]:
        return [self._adapters[name] for name in self.names()]
