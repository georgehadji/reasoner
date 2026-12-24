"""Tests for SearchClient factory routing and SearchService integration."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from reasoner.application.services.search_service import SearchService
from reasoner.core.exceptions import ProviderUnavailableError


class TestSearchServiceRouting:
    """Verify SearchService.search() routes through get_search_client factory."""

    @pytest.mark.asyncio
    async def test_search_service_uses_factory(self):
        """SearchService.search must call get_search_client, not get_discovery_client directly."""
        mock_client = AsyncMock()
        mock_client.search.return_value = [
            {"title": "Test", "url": "http://example.com", "snippet": "result"}
        ]

        with patch("reasoner.core.ports.search_port.get_search_client", new_callable=AsyncMock) as mock_factory:
            mock_factory.return_value = (mock_client, None)
            service = SearchService()
            results = await service.search("test query", source_type="general", num_results=5)

        mock_factory.assert_awaited_once()
        mock_client.search.assert_awaited_once_with("test query", num_results=5, source_type="general")
        assert len(results) == 1
        assert results[0]["title"] == "Test"

    @pytest.mark.asyncio
    async def test_search_service_failure_raises(self):
        """An empty list means "nothing found", so a dead backend raises (hunt 2026-12-23 D7)."""
        with patch("reasoner.core.ports.search_port.get_search_client") as mock_factory:
            mock_factory.side_effect = RuntimeError("search unavailable")
            service = SearchService()
            with pytest.raises(RuntimeError, match="search unavailable"):
                await service.search("test query")


class TestGetSearchClientFactory:
    """Verify get_search_client factory selects the correct implementation."""

    @pytest.mark.asyncio
    async def test_perplexity_selected_when_openrouter_key_present(self):
        """When OPENROUTER_API_KEY is set, return PerplexitySearchClient."""
        from reasoner.infrastructure.search.discovery import get_search_client

        with patch("reasoner.infrastructure.search.discovery.settings") as mock_settings:
            mock_settings.OPENROUTER_API_KEY = "sk-or-test-key"
            mock_settings.PERPLEXITY_API_KEY = ""
            with patch("reasoner.infrastructure.search.discovery.PerplexitySearchClient") as mock_pplx:
                mock_instance = MagicMock()
                mock_pplx.return_value = mock_instance
                client, source_type = await get_search_client()
                mock_pplx.assert_called_once()
                assert client is mock_instance

    @pytest.mark.asyncio
    async def test_fallback_client_when_all_keys_missing(self):
        """With no backend keys, the factory falls back to PerplexitySearchClient (strategy 4)."""
        from reasoner.infrastructure.search.discovery import get_search_client

        with patch("reasoner.infrastructure.search.discovery.settings") as mock_settings:
            mock_settings.OPENROUTER_API_KEY = ""
            mock_settings.PERPLEXITY_API_KEY = ""
            mock_settings.TAVILY_API_KEY = ""
            mock_settings.TAVILY_SEARCH_ENABLED = False
            mock_settings.BRAVE_SEARCH_API_KEY = ""
            mock_settings.BRAVE_SEARCH_ENABLED = False
            with patch("reasoner.infrastructure.search.discovery.PerplexitySearchClient") as mock_pplx:
                mock_instance = MagicMock()
                mock_pplx.return_value = mock_instance
                client, source_type = await get_search_client()

        mock_pplx.assert_called_once()
        assert client is mock_instance


# ── hunt 2026-12-23 D7: a failed search raises, [] means nothing was found ──


class _Client:
    """Fails on the queries in ``dead`` (all of them when None), else returns ``rows``."""

    def __init__(self, rows=(), dead=()):
        self.rows, self.dead, self.calls = list(rows), dead, 0

    async def search(self, query, **_):
        self.calls += 1
        if self.dead is None or query in self.dead:
            raise ProviderUnavailableError("Search backend unavailable")
        return [{**r, "url": f"{r['url']}/{query}"} for r in self.rows]


_ROW = {"title": "t", "url": "https://example.com", "content": "c"}


@pytest.fixture
def search_api(monkeypatch):
    """POST /api/search on a fake backend; returns (response, served flags)."""
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from reasoner.api.routes import run as route
    from reasoner.infrastructure.search import discovery

    def _post(client, smart):
        log = []

        async def _admit(*_a, **_k):
            return object()

        async def _close(_charge, *, served: bool):
            log.append(served)

        async def _factory(**_):
            return client, None

        async def _sub_queries(query, model_id=None):
            return ["one", "two"]

        monkeypatch.setattr(route, "admit_flat_charge", _admit)
        monkeypatch.setattr(route, "close_flat_charge", _close)
        monkeypatch.setattr("reasoner.core.ports.search_port.get_search_client", _factory)
        monkeypatch.setattr(discovery, "get_search_client", _factory)
        monkeypatch.setattr(discovery, "_decompose_query", _sub_queries)
        app = FastAPI()
        app.include_router(route.router)
        app.dependency_overrides[route.check_rate_limit] = lambda: None
        app.dependency_overrides[route.get_optional_user] = lambda: None
        app.dependency_overrides[route.get_search_service] = SearchService
        body = {"query": "tides", "source_type": "general", "num_results": 5, "smart": smart}
        return TestClient(app).post("/api/search", json=body), log

    return _post


@pytest.mark.parametrize("smart", [False, True])
def test_a_dead_backend_is_a_503_and_not_charged(search_api, smart):
    resp, served = search_api(_Client(dead=None), smart)
    assert resp.status_code == 503
    assert served == [False]


@pytest.mark.parametrize("smart", [False, True])
def test_a_genuine_empty_result_is_a_200_and_charged(search_api, smart):
    resp, served = search_api(_Client(), smart)
    assert resp.status_code == 200 and resp.json()["results"] == []
    assert served == [True]


def test_one_failed_sub_query_still_serves_the_others(search_api):
    resp, served = search_api(_Client([_ROW], dead=("one",)), True)
    assert [r["url"] for r in resp.json()["results"]] == ["https://example.com/two"]
    assert served == [True]


async def test_a_failure_is_not_cached_but_an_empty_result_is(monkeypatch):
    client = _Client(dead=None)
    monkeypatch.setattr(
        "reasoner.core.ports.search_port.get_search_client", AsyncMock(return_value=(client, None))
    )
    service = SearchService()
    with pytest.raises(ProviderUnavailableError):
        await service.search("q")
    client.dead = ()
    assert await service.search("q") == []
    assert await service.search("q") == []
    assert client.calls == 2


@pytest.mark.parametrize("module,name", [
    ("tavily_adapter", "TavilyAdapter"), ("brave_adapter", "BraveSearchAdapter"),
])
@pytest.mark.parametrize("key", ["", "k"])
async def test_an_adapter_raises_without_a_key_and_on_a_failed_call(module, name, key):
    import importlib

    import httpx

    adapter = getattr(importlib.import_module(f"reasoner.infrastructure.search.{module}"), name)(
        api_key=key
    )
    adapter._api_key = key  # an empty argument falls back to the environment
    adapter._get = adapter._post = AsyncMock(side_effect=httpx.ConnectError("down"))
    with pytest.raises(ProviderUnavailableError):
        await adapter.search("q")


@pytest.mark.parametrize("module,name,url", [
    ("tavily_adapter", "TavilyAdapter", "_TAVILY_SEARCH"),
    ("brave_adapter", "BraveSearchAdapter", "_BRAVE_BASE"),
])
async def test_a_search_leaves_no_connection_open(monkeypatch, module, name, url):
    """No flow closes its adapter, so the request has to close its own connection."""
    import asyncio
    import importlib

    closed_by_client = asyncio.Event()

    async def serve(reader, writer):
        head = await reader.readuntil(b"\r\n\r\n")
        length = [h for h in head.lower().split(b"\r\n") if h.startswith(b"content-length:")]
        if length:
            await reader.readexactly(int(length[0].split(b":")[1]))
        writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\n{}")
        await writer.drain()
        if not await reader.read():  # end of stream: the client hung up
            closed_by_client.set()
        writer.close()

    server = await asyncio.start_server(serve, "127.0.0.1", 0)
    try:
        port = server.sockets[0].getsockname()[1]
        mod = importlib.import_module(f"reasoner.infrastructure.search.{module}")
        monkeypatch.setattr(mod, url, f"http://127.0.0.1:{port}/")
        adapter = getattr(mod, name)(api_key="k")  # still referenced: no garbage collection
        assert await adapter.search("q") == []
        await asyncio.wait_for(closed_by_client.wait(), 3)
    finally:
        server.close()


async def test_search_clients_share_one_ssl_context(monkeypatch):
    """Loading the CA store blocks the event loop, so it must happen once, not per search."""
    from reasoner.infrastructure import search

    seen = []
    monkeypatch.setattr(search.httpx, "AsyncClient", lambda **kw: seen.append(kw["verify"]))
    search.request_client(timeout=1.0)
    search.request_client(timeout=2.0)
    assert seen[0] is seen[1]


_FLOW_SEARCHES = [
    ("article_phases", "run_article_retrieve_sources_phase", "article.source_search"),
    ("brainstorming", "run_brainstorm_prior_art_search_phase", "brainstorming.prior_art_search"),
    ("coding_phases", "run_coding_library_search_phase", "coding.library_search"),
    ("coding_phases", "run_coding_cve_search_phase", "coding.cve_search"),
    ("debate", "run_debate_evidence_search_phase", "debate.evidence_search"),
    ("dialectical_phases", "run_scientific_literature_search_phase", "scientific.literature_search"),
    ("dialectical_phases", "run_bayesian_prior_search_phase", "bayesian.prior_search"),
    ("dialectical_phases", "run_analogical_web_search_phase", "analogical.web_search"),
    ("jury", "run_jury_evidence_search_phase", "jury.evidence_search"),
    ("perspective_phases", "run_multi_perspective_research_phase", "multi_perspective.research_search"),
    ("writing_phases", "run_writing_source_retrieval_phase", "writing.source_search"),
]


@pytest.mark.parametrize("module,phase,site", _FLOW_SEARCHES)
async def test_a_dead_backend_is_recorded_and_the_phase_goes_on(monkeypatch, module, phase, site):
    import importlib

    from reasoner.domain.pipeline_state import PipelineState

    flow = importlib.import_module(f"reasoner.application.flows.{module}")
    factory = AsyncMock(return_value=(_Client(dead=None), None))
    monkeypatch.setattr(
        "reasoner.infrastructure.search.discovery.get_search_client_for_method", factory
    )
    if hasattr(flow, "get_search_client_for_method"):
        monkeypatch.setattr(flow, "get_search_client_for_method", factory)
    services = MagicMock()
    services.call_llm = AsyncMock(return_value=('{"queries": ["a", "b"]}', {}))
    state = PipelineState(problem="Should we migrate to Postgres?")
    state.preset_name = "debate-budget"
    await getattr(flow, phase)(state, services)
    assert [d.split(":")[0] for d in state.degradations].count(site) == 2
