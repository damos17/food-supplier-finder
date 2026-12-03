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


def main() -> int:
    """Collect the demo answers, enrich them and pin them.

    Run it inside the container: `python -m app.prewarm`. The answer is
    written to the same database the application reads, so the interface
    serves it afterwards without touching the network.
    """
    import asyncio

    from .main import app as fastapi_app
    from .prewarm_runner import warm_up

    logging.basicConfig(level=logging.INFO, format="%(message)s")

    async def _run() -> dict[str, int]:
        from contextlib import AsyncExitStack

        # The lifespan sets the store, the budget and the registry: the
        # warm-up uses the very same ones the interface uses.
        async with AsyncExitStack() as stack:
            await stack.enter_async_context(
                fastapi_app.router.lifespan_context(fastapi_app)
            )
            return await warm_up(fastapi_app)

    counts = asyncio.run(_run())
    log.info(
        "done: %s запросов, %s поставщиков, %s строк «почему связаться», "
        "%s закреплено",
        counts.get("queries", 0), counts.get("suppliers", 0),
        counts.get("why", 0), counts.get("pinned", 0),
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())


__all__ = ["DEMO_QUERIES", "DemoQuery", "demo_query_strings", "main"]
