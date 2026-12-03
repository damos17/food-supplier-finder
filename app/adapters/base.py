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

    # The identity of the source behind the adapter. It does NOT change with
    # the mode: the live adapter and the fixture adapter of one provider
    # are the same source. The name is what the panel shows and what the
    # records carry, so a source must not read "satu-live" in one mode and
    # "satu" in the other.
    source: str = ""

    # fixture | live - where the data comes from right now.
    mode: str = "fixture"

    # Why the adapter cannot serve the requested region, if it cannot.
    # The codes are stable so the front end can show an honest text; the
    # human wording belongs to the interface, not to the back end.
    #
    #   no_regional_coverage - the source works, but it has no data for the
    #                         region this demo searches in. That is not a
    #                         technical failure and must not look like one.
    reason: str | None = None

    def __init_subclass__(cls, **kwargs) -> None:
        super().__init_subclass__(**kwargs)
        # A subclass that does not name its source inherits the parent's.
        if not cls.__dict__.get("source"):
            cls.source = cls.source or ""

    @abstractmethod
    def search(self, query: str, city: str | None = None, limit: int = 20) -> list[SupplierRecord]:
        """Return supplier records for a query. Must not raise on empty results."""

    @abstractmethod
    def available(self) -> bool:
        """True when the adapter can serve real (non-mock) data right now."""

    def detail(self, supplier_id: str) -> dict[str, Any] | None:
        """Extra data for one supplier (offers, contacts). Optional."""
        return None

    def identity(self) -> str:
        """The source identity, without the mode suffix."""
        return self.source or self.name


class AdapterRegistry:
    """Registry of available adapters, keyed by name."""

    def __init__(self) -> None:
        self._adapters: dict[str, SourceAdapter] = {}

    def register(self, adapter: SourceAdapter) -> None:
        """Register an adapter under its name.

        One adapter per source identity: the live and the fixture variant of
        one provider are the same source, so the second one replaces the
        first. Without this the panel would show the same source twice -
        once in the fixture mode and once in the live mode.
        """
        self._adapters[adapter.name] = adapter

    def register_source(self, adapter: SourceAdapter) -> None:
        """Register an adapter, replacing the one of the same source."""
        for name, existing in list(self._adapters.items()):
            if existing.identity() == adapter.identity() and name != adapter.name:
                del self._adapters[name]
        self.register(adapter)

    def get(self, name: str) -> SourceAdapter | None:
        return self._adapters.get(name)

    def get_by_identity(self, identity: str) -> SourceAdapter | None:
        """The adapter for a source identity, whatever the mode.

        The panel and the client use the identity - "satu" - while the
        registry is keyed by the adapter name, which carries the mode:
        "satu-live". Both must work, and the identity is the one that
        belongs in the URL and in the cached data.
        """
        adapter = self._adapters.get(identity)
        if adapter is not None:
            return adapter
        for candidate in self.all():
            if candidate.identity() == identity:
                return candidate
        return None

    def names(self) -> list[str]:
        return sorted(self._adapters)

    def all(self) -> list[SourceAdapter]:
        return [self._adapters[name] for name in self.names()]
