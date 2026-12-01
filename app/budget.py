# Copyright (c) 2026 Daniil Apukhtin. Provided for evaluation purposes only. All rights reserved. See LICENSE.
"""Live-search budget and limits.

Rules (agreed in the thread):
  * 5 live searches per calendar day across ALL third-party users combined;
  * at most 2 live searches per calendar day from a single client IP;
  * cached demo requests are unlimited;
  * the team and the product owner bypass the limits via the owner token
    from .env.

The counter is persisted in SQLite (table `usage_counters`), so the limit
survives a restart and cannot be trivially reset by restarting the app.
"""

from __future__ import annotations

import hmac
import os
from dataclasses import dataclass
from datetime import date, datetime, timezone

from .store import SQLiteStore

SCOPE_TOTAL = "daily_total"
SCOPE_IP = "daily_ip"
# LLM calls are budgeted separately from live searches: a summary costs money
# even when no live source was queried, and the owner bypass must not open an
# unlimited hole in the provider's quota.
SCOPE_LLM_TOTAL = "daily_llm_total"
SCOPE_LLM_IP = "daily_llm_ip"


@dataclass
class LimitDecision:
    """Outcome of a limit check.

    `allowed`  - live search may run, consume a slot.
    `cached`   - live search refused, serve the cache instead.
    `owner`    - owner token bypassed the limit.
    """

    allowed: bool
    reason: str = ""
    total_used: int = 0
    total_limit: int = 0
    ip_used: int = 0
    ip_limit: int = 0
    bypassed: bool = False

    @property
    def degraded(self) -> bool:
        return not self.allowed


class BudgetManager:
    """Enforces the live-search budget against the persistent counters."""

    def __init__(self, store: SQLiteStore, daily_total: int | None = None,
                 daily_per_ip: int | None = None,
                 daily_llm_total: int | None = None,
                 daily_llm_per_ip: int | None = None) -> None:
        self.store = store
        self.daily_total = int(daily_total if daily_total is not None
                               else os.getenv("LIVE_SEARCH_DAILY_TOTAL", "5"))
        self.daily_per_ip = int(daily_per_ip if daily_per_ip is not None
                                else os.getenv("LIVE_SEARCH_DAILY_PER_IP", "2"))
        self.daily_llm_total = int(daily_llm_total if daily_llm_total is not None
                                   else os.getenv("LLM_CALLS_DAILY_TOTAL", "150"))
        self.daily_llm_per_ip = int(daily_llm_per_ip if daily_llm_per_ip is not None
                                    else os.getenv("LLM_CALLS_DAILY_PER_IP", "20"))

    # -- helpers ------------------------------------------------------------
    @staticmethod
    def _today() -> str:
        return date.today().isoformat()

    @staticmethod
    def is_owner(token: str | None) -> bool:
        """Constant-time owner token check. Empty configured token = no bypass."""
        expected = os.getenv("OWNER_TOKEN", "").strip()
        if not expected or not token:
            return False
        return hmac.compare_digest(token.strip(), expected)

    # -- checks -------------------------------------------------------------
    def check(self, client_ip: str, owner_token: str | None = None) -> LimitDecision:
        """Check whether a live search is allowed, without consuming a slot."""
        if self.is_owner(owner_token):
            return LimitDecision(
                allowed=True, reason="owner bypass", bypassed=True,
                total_limit=self.daily_total, ip_limit=self.daily_per_ip,
            )

        today = self._today()
        total_used = self.store.counter_get(SCOPE_TOTAL, "all", today)
        ip_used = self.store.counter_get(SCOPE_IP, client_ip, today)

        if total_used >= self.daily_total:
            return LimitDecision(
                allowed=False,
                reason="live search daily limit for all users exhausted",
                total_used=total_used, total_limit=self.daily_total,
                ip_used=ip_used, ip_limit=self.daily_per_ip,
            )
        if ip_used >= self.daily_per_ip:
            return LimitDecision(
                allowed=False,
                reason="live search daily limit for this IP exhausted",
                total_used=total_used, total_limit=self.daily_total,
                ip_used=ip_used, ip_limit=self.daily_per_ip,
            )
        return LimitDecision(
            allowed=True, total_used=total_used, total_limit=self.daily_total,
            ip_used=ip_used, ip_limit=self.daily_per_ip,
        )

    def consume(self, client_ip: str) -> None:
        """Consume one live-search slot for the total and the IP counters."""
        today = self._today()
        self.store.counter_increment(SCOPE_TOTAL, "all", today)
        self.store.counter_increment(SCOPE_IP, client_ip, today)

    # -- LLM budget ---------------------------------------------------------
    def check_llm(self, client_ip: str, owner_token: str | None = None) -> LimitDecision:
        """Check the LLM call budget.

        The owner bypass does NOT apply here: an owner request still spends the
        provider's quota, and the point of this budget is to keep a runaway
        loop or a busy demo from eating the whole day's allowance.
        """
        today = self._today()
        total_used = self.store.counter_get(SCOPE_LLM_TOTAL, "all", today)
        ip_used = self.store.counter_get(SCOPE_LLM_IP, client_ip, today)

        if total_used >= self.daily_llm_total:
            return LimitDecision(
                allowed=False,
                reason="LLM call daily limit for all users exhausted",
                total_used=total_used, total_limit=self.daily_llm_total,
                ip_used=ip_used, ip_limit=self.daily_llm_per_ip,
            )
        if ip_used >= self.daily_llm_per_ip:
            return LimitDecision(
                allowed=False,
                reason="LLM call daily limit for this IP exhausted",
                total_used=total_used, total_limit=self.daily_llm_total,
                ip_used=ip_used, ip_limit=self.daily_llm_per_ip,
            )
        return LimitDecision(
            allowed=True, total_used=total_used, total_limit=self.daily_llm_total,
            ip_used=ip_used, ip_limit=self.daily_llm_per_ip,
        )

    def consume_llm(self, client_ip: str) -> None:
        """Consume one LLM call slot for the total and the IP counters."""
        today = self._today()
        self.store.counter_increment(SCOPE_LLM_TOTAL, "all", today)
        self.store.counter_increment(SCOPE_LLM_IP, client_ip, today)

    def usage(self, client_ip: str | None = None) -> dict[str, int]:
        today = self._today()
        return {
            "total_used": self.store.counter_get(SCOPE_TOTAL, "all", today),
            "total_limit": self.daily_total,
        }

    def reset(self, client_ip: str | None = None) -> None:
        """Clear counters for today. Used by tests and by the owner in dev."""
        today = self._today()
        self.store.counter_reset(SCOPE_TOTAL, "all", today)
        if client_ip:
            self.store.counter_reset(SCOPE_IP, client_ip, today)
