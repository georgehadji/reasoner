"""Port: fetch web pages and return their readable text.

Application flows (deep read, Prism's scrape action) used to import
``reasoner.scraper``, a root shim over ``infrastructure.scraper``, which hid an
application -> infrastructure edge from contract 2 (audit 8, WS1-3). Each
composition root injects the adapter: ``api/__init__.py`` lifespan, ``main.py``
and ``headless.py``.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any

#: ``(urls, max_length) -> [{"url", "title", "content", ...}]``
Scraper = Callable[[list[str], int], Awaitable[list[dict[str, Any]]]]
_SCRAPER: Scraper | None = None


def set_scraper(scraper: Scraper | None) -> None:
    """Inject the scraper adapter. Accepts None so a test can reset."""
    global _SCRAPER
    _SCRAPER = scraper


async def scrape_urls(urls: list[str], max_length: int = 10000) -> list[dict[str, Any]]:
    if _SCRAPER is None:
        raise RuntimeError(
            "Scraper not injected; call set_scraper() at startup "
            "(api/__init__.py lifespan, main.py, headless.py)."
        )
    return await _SCRAPER(urls, max_length)
