# Copyright (c) 2026 Daniil Apukhtin. Provided for evaluation purposes only. All rights reserved. See LICENSE.
"""The demo queries, and the command that warms them up.

The reviewer opens the demo days or weeks after the letter. A live
search would be the wrong way to answer them: the daily limits are
small, the quota of 2GIS is finite, and the answer would differ from
day to day. So the demo answers are collected once, pinned, and served
from the cache afterwards.

`python -m app.prewarm` collects them and pins them. The pinned entry
does not expire, so the demo survives the three weeks between the letter
and the review.

The list of the demo queries is here and not in the README only, so
the warm-up and the documentation cannot drift apart.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class DemoQuery:
    """One demo query: what to ask, where, and what it shows."""

    query: str
    city: str
    source: str = "satu"
    shows: str = ""


# The seven demo queries. The list is fixed: the README and the hints
# under the search field show the same seven.
DEMO_QUERIES: tuple[DemoQuery, ...] = (
    DemoQuery("напитки", "Алматы", shows="кофе, чай, соки"),
    DemoQuery("овощи и фрукты", "Алматы", shows="овощи, сухофрукты"),
    DemoQuery("бакалея", "Алматы", shows="масло, специи, крупы"),
    DemoQuery("молочные продукты", "Алматы", shows="молоко, мороженое"),
    DemoQuery("хлебобулочные", "Алматы", shows="дрожжи, начинки"),
    DemoQuery("упаковка", "Алматы", shows="упаковочные материалы, посуда"),
    DemoQuery("овощи и фрукты", "Астана", shows="овощи, сухофрукты"),
)


def demo_query_strings() -> list[str]:
    """The demo queries as the reader types them."""
    return [f"{q.query} — {q.city}" for q in DEMO_QUERIES]


def _select_queries(selectors: list[str] | None) -> tuple[DemoQuery, ...] | None:
    """The demo queries named on the command line, or all seven if none given.

    Returns None if a name on the command line does not match any demo
    query: that is a command-line mistake, and it is better to refuse
    the whole run than to silently pin six out of seven and skip a
    typo without telling anyone.
    """
    if not selectors:
        return DEMO_QUERIES
    by_string = dict(zip(demo_query_strings(), DEMO_QUERIES))
    chosen = []
    for name in selectors:
        if name not in by_string:
            log.error("unknown demo query: %r (expected one of %s)",
                      name, demo_query_strings())
            return None
        chosen.append(by_string[name])
    return tuple(chosen)


def _print_table(results: list, show_why_text: bool = False) -> None:
    """The table @product asked for: suppliers, phone, why, pinned."""
    header = f"{'запрос':<22}{'город':<10}{'постав.':>8}{'телеф.':>8}{'почему':>8}  закрепл."
    print(header)
    print("-" * len(header))
    for r in results:
        status = "да" if r.pinned else ("нет: " + r.skip_reason if r.skip_reason else "нет")
        print(f"{r.query:<22}{r.city:<10}{r.suppliers:>8}{r.with_phone:>8}"
              f"{r.why_lines:>8}  {status}")
    if show_why_text:
        print()
        for r in results:
            if not r.why_text:
                continue
            print(f"--- {r.query} / {r.city} ---")
            for supplier_id, text in r.why_text.items():
                print(f"  {supplier_id}: {text}")


async def _with_app(coro_factory):
    """Run `coro_factory(app)` inside the application's own lifespan.

    The lifespan sets the store, the budget and the registry: the
    warm-up and the pin-only path use the very same ones the interface
    uses, not a second copy that could drift from it.
    """
    from contextlib import AsyncExitStack

    from .main import app as fastapi_app

    async with AsyncExitStack() as stack:
        await stack.enter_async_context(fastapi_app.router.lifespan_context(fastapi_app))
        return await coro_factory(fastapi_app)


def main(argv: list[str] | None = None) -> int:
    """Collect the demo answers, enrich them, and pin them - or just one half.

    Three ways to run it, all inside the container:

      `python -m app.prewarm`
          Collect, enrich, and pin everything that came back healthy in
          one pass. The quick path; use it when nothing needs a human
          to look at it first.

      `python -m app.prewarm --no-pin`
          Collect and enrich, print the full table AND the full "why
          contact" text, pin nothing. This is the review step: a human
          reads the lines the model wrote about pages it does not
          trust before any of it is shown to a reviewer for three
          weeks.

      `python -m app.prewarm --pin-only [запрос — город ...]`
          Pin whatever already sits in the cache for the named queries
          (or all seven, if none are named). No network call, no model
          call. A query is pinned only if both halves of its answer -
          the suppliers and the "why contact" lines - are already in
          the cache and non-empty; otherwise it is skipped and the
          command exits non-zero.

    Every mode refuses to run without `OWNER_TOKEN` in the environment,
    before touching the network: without it the warm-up would spend the
    five-per-day anonymous budget instead of the owner's, and silently
    pin an empty answer once that runs out.
    """
    import argparse
    import asyncio
    import os

    from .prewarm_runner import pin_only, warm_up

    logging.basicConfig(level=logging.INFO, format="%(message)s")

    parser = argparse.ArgumentParser(prog="python -m app.prewarm")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--no-pin", action="store_true",
                       help="collect and print, pin nothing")
    mode.add_argument("--pin-only", nargs="*", default=None, metavar="QUERY",
                       help="pin already-cached queries, no network or LLM calls")
    args = parser.parse_args(argv)

    if not os.getenv("OWNER_TOKEN", "").strip():
        log.error(
            "OWNER_TOKEN is not set. Refusing to run: without it this command "
            "spends the anonymous daily budget instead of the owner's, and "
            "once that runs out it pins an empty answer without a warning."
        )
        return 1

    if args.pin_only is not None:
        queries = _select_queries(args.pin_only)
        if queries is None:
            return 1
        results = asyncio.run(_with_app(lambda app: pin_only(app, queries)))
        _print_table(results)
        if not all(r.pinned for r in results):
            log.error("not all requested queries were pinned")
            return 1
        return 0

    pin = not args.no_pin
    results = asyncio.run(_with_app(lambda app: warm_up(app, pin=pin)))
    _print_table(results, show_why_text=args.no_pin)

    if args.no_pin:
        # Nothing was meant to be pinned in this mode; a degraded query
        # is reported in the table, not treated as a command failure.
        return 0

    if not all(r.pinned for r in results):
        log.error("not all seven demo queries were pinned, see the table above")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())


__all__ = ["DEMO_QUERIES", "DemoQuery", "demo_query_strings", "main"]
