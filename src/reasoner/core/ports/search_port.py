"""Search service port interface — implemented by search adapters in infrastructure/.

Moved from infrastructure/search/port.py to eliminate core -> infrastructure dependency.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any, Literal, Protocol

SourceType = Literal["general", "academic", "social", "news", "code"]


class SearchServicePort(Protocol):
    """Port for Web Search functionality.

    ``search`` returns ``[]`` only when the backend answered and found nothing.
    Anything else (no key, an outage, a refused request) raises
    ``ProviderUnavailableError``: callers charge for a returned list, and an
    outage must not read as "no results" (hunt 2026-12-23 D7).
    """

    async def search(
        self,
        query: str,
        num_results: int = 10,
        categories: list[str] | None = None,
        source_type: SourceType | None = None,
        domain: str | None = None,
    ) -> list[dict[str, Any]]: ...

    async def close(self) -> None: ...


# ── Search-client factory, injected at startup (api/__init__.py lifespan) ──
# Same shape as model_registry_port: application code awaits
# get_search_client() and never imports infrastructure.search.discovery
# (audit 8, WS1-4). The factory returns (client, resolved source_type).
SearchClientFactory = Callable[..., Awaitable[tuple[SearchServicePort, Any]]]
_SEARCH_CLIENT_FACTORY: SearchClientFactory | None = None


def set_search_client_factory(factory: SearchClientFactory) -> None:
    global _SEARCH_CLIENT_FACTORY
    _SEARCH_CLIENT_FACTORY = factory


async def get_search_client(**kwargs: Any) -> tuple[SearchServicePort, Any]:
    if _SEARCH_CLIENT_FACTORY is None:
        raise RuntimeError(
            "Search client factory not injected; call set_search_client_factory() "
            "at startup (see api/__init__.py lifespan)."
        )
    return await _SEARCH_CLIENT_FACTORY(**kwargs)
