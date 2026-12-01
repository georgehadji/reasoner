"""Fill the core ports every pipeline entry point needs.

Each composition root (api lifespan, ``main.py``, ``headless.py``, the stdio
``mcp_server.py``) called the setters by hand, and the stdio MCP server called
none, so its runs searched and scraped nothing without raising: the flows log
and continue when a port is empty (audit 8 Phase 6 review).
"""

from __future__ import annotations


def inject_core_ports() -> None:
    from reasoner.core.ports.model_registry_port import set_model_registry_port
    from reasoner.core.ports.scraper_port import set_scraper
    from reasoner.core.ports.search_port import set_search_client_factory
    from reasoner.core.search import set_build_provider
    from reasoner.infrastructure.llm.registry import RegistryAdapter, build_provider
    from reasoner.infrastructure.scraper import scrape_urls
    from reasoner.infrastructure.search.discovery import get_search_client

    set_build_provider(build_provider)
    set_model_registry_port(RegistryAdapter())
    set_search_client_factory(get_search_client)
    set_scraper(scrape_urls)
