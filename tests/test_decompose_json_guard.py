"""Tests for decompose query JSON guard."""

from __future__ import annotations

from unittest.mock import AsyncMock, patch

import pytest

from reasoner.infrastructure.search import discovery
from reasoner.infrastructure.search.discovery import _decompose_query


@pytest.mark.asyncio
async def test_decompose_malformed_json_graceful():
    """
    If the LLM returns non-JSON, _decompose_query should fall back
    to an empty list instead of crashing.
    """
    # Patch the lazy provider getter so no real LLM is called.
    #
    # _decompose_query lives in reasoner.infrastructure.search.discovery.
    # discovery.py keeps
    # its own independent _get_build_provider()/_build_provider cache rather
    # than reusing core.search's DI-injected one -- core.search's version is
    # set by api/__init__.py at FastAPI bootstrap but is never read by
    # discovery.py (and CLI entry points main.py/headless.py never call
    # set_build_provider() at all), so patching core.search's copy is a
    # no-op here: the function's __globals__ are discovery.py's, not
    # core.search's, regardless of which module name it was imported under.
    mock_provider = AsyncMock()
    mock_provider.complete_with_retry = AsyncMock(return_value="not json")
    with patch(
        "reasoner.infrastructure.search.discovery._get_build_provider",
        return_value=lambda _mid: mock_provider,
    ):
        result = await _decompose_query("test query")
        assert result == []


_GOOD = '["a tides", "b moon"]'


async def _decomposed(monkeypatch, replies):
    """Run one smart search twice; return the models asked and the queries searched."""
    asked, searched = [], []

    class _Provider:
        def __init__(self, index):
            self.index = index

        async def complete_with_retry(self, **_):
            asked.append(self.index)
            return replies[self.index]

    class _Client:
        async def search(self, query, **_):
            searched.append(query)
            return [{"title": query, "url": f"http://x/{query[:1]}", "content": query}]

    async def _factory(**_):
        return _Client(), None

    models = discovery._DECOMPOSITION_MODELS
    monkeypatch.setattr(
        discovery, "_get_build_provider", lambda: lambda m: _Provider(models.index(m))
    )
    monkeypatch.setattr(discovery, "get_search_client", _factory)
    monkeypatch.setattr(discovery, "_DECOMPOSITION_CACHE", {})
    for _ in range(2):
        await discovery.smart_search("how does the moon cause tides")
    return asked, searched


@pytest.mark.parametrize("replies,asked", [
    (["Sure! here you go", _GOOD, _GOOD], [0, 1]),
    ([f"```json\n{_GOOD}\n```", "", ""], [0]),
])
async def test_a_usable_reply_is_found_and_cached(monkeypatch, replies, asked):
    """A cached failure used to answer for the fallback models."""
    got = await _decomposed(monkeypatch, replies)
    assert got == (asked, ["a tides", "b moon"] * 2)


async def test_no_usable_reply_is_not_cached(monkeypatch):
    got = await _decomposed(monkeypatch, ["[]", '{"a": 1}', "no"])
    assert got == ([0, 1, 2] * 2, ["moon cause tides"] * 2)
