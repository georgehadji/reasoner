"""Fill the core ports every pipeline entry point needs.

Each composition root (api lifespan, ``main.py``, ``headless.py``, the stdio
``mcp_server.py``) called the setters by hand, and the stdio MCP server called
none, so its runs searched and scraped nothing without raising: the flows log
and continue when a port is empty (audit 8 Phase 6 review).
"""

from __future__ import annotations

import logging

logger = logging.getLogger(__name__)


def inject_core_ports() -> None:
    """The one composition root for what every entry point shares (audit 8 WS1-10).

    The API lifespan adds only what needs a server: the credit-service provider
    and the shared Valkey cache.
    """
    from reasoner.core.ports.model_registry_port import set_model_registry_port
    from reasoner.core.ports.scraper_port import set_scraper
    from reasoner.core.ports.search_port import set_search_client_factory
    from reasoner.infrastructure.decision import inject_decision_port
    from reasoner.infrastructure.llm.registry import RegistryAdapter
    from reasoner.infrastructure.scraper import scrape_urls
    from reasoner.infrastructure.search.discovery import get_search_client

    set_model_registry_port(RegistryAdapter())
    set_search_client_factory(get_search_client)
    set_scraper(scrape_urls)
    inject_decision_port()  # jev in HyperGate (JEV_MODE); a no-op when off
    _inject_memory_port()


def _inject_memory_port() -> None:
    """Best-effort: a broken neuro config leaves recall returning [], not a dead app."""
    try:
        from reasoner.core.ports.memory_port import set_memory_port
        from reasoner.neuro.server import get_neuro_service

        set_memory_port(get_neuro_service())
    except Exception as exc:
        logger.warning("Memory port unavailable, neuro recall disabled: %s", exc)
