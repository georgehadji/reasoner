"""Tests for Neuro Embedding Provider Fallbacks."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import asyncio

import pytest

from reasoner.neuro.config import ProviderConfig, ResilientProviderConfig
from reasoner.neuro.providers import (
    OpenAIEmbedding,
    ResilientEmbedding,
)


class TestResilientEmbedding:
    @pytest.mark.asyncio
    async def test_embed_fallback_on_primary_failure(self):
        config = ResilientProviderConfig(
            primary=ProviderConfig(provider="openai", model="text-embedding-ada-002", api_key="bad"),
            fallbacks=[ProviderConfig(provider="ollama", model="nomic-embed-text", api_base="http://localhost:11434")],
            circuit_breaker_threshold=1
        )
        resilient = ResilientEmbedding(config)

        # Mock primary to fail
        mock_primary_embed = AsyncMock(side_effect=Exception("Primary failed"))
        resilient.primary.embed = mock_primary_embed

        # Mock fallback to succeed
        mock_fallback_embed = AsyncMock(return_value=[0.1, 0.2, 0.3])
        resilient.fallbacks[0].embed = mock_fallback_embed

        result = await resilient.embed("test text")

        assert result == [0.1, 0.2, 0.3]
        mock_primary_embed.assert_called_once_with("test text")
        mock_fallback_embed.assert_called_once_with("test text")
        assert resilient.failed_over is True
        assert resilient.active_label == "ollama/nomic-embed-text"

    @pytest.mark.asyncio
    async def test_circuit_breaker_skips_primary_after_threshold(self):
        config = ResilientProviderConfig(
            primary=ProviderConfig(provider="openai", model="text-embedding-ada-002", api_key="bad"),
            fallbacks=[ProviderConfig(provider="ollama", model="nomic-embed-text", api_base="http://localhost:11434")],
            circuit_breaker_threshold=1
        )
        resilient = ResilientEmbedding(config)

        # Mock primary to fail
        resilient.primary.embed = AsyncMock(side_effect=Exception("Primary failed"))
        # Mock fallback to succeed
        resilient.fallbacks[0].embed = AsyncMock(return_value=[0.1, 0.2, 0.3])

        # First call fails primary, trips breaker
        await resilient.embed("call 1")
        assert resilient.breaker.is_open is True

        # Second call should skip primary entirely
        resilient.primary.embed.reset_mock()
        await resilient.embed("call 2")

        resilient.primary.embed.assert_not_called()
        assert resilient.fallbacks[0].embed.call_count == 2

class TestOpenAIEmbedding:
    @pytest.mark.asyncio
    async def test_embed_makes_correct_request(self):
        config = ProviderConfig(
            provider="openai",
            model="text-embedding-3-small",
            api_key="test-key",
            api_base="https://api.openai.com/v1",
        )
        provider = OpenAIEmbedding(config)

        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_response.json.return_value = {
            "data": [{"embedding": [0.4, 0.5, 0.6]}]
        }
        mock_response.raise_for_status = lambda: None

        mock_client = AsyncMock()
        mock_client.post.return_value = mock_response

        with patch.object(provider, "_get_client", return_value=mock_client):
            result = await provider.embed("hello")

        assert result == [0.4, 0.5, 0.6]
        mock_client.post.assert_called_once()
        call_args = mock_client.post.call_args
        assert call_args[1]["json"]["model"] == "text-embedding-3-small"
        assert call_args[1]["json"]["input"] == "hello"
        assert "Authorization" in call_args[1]["headers"]


def _chain(threshold: int = 3) -> ResilientEmbedding:
    return ResilientEmbedding(ResilientProviderConfig(
        primary=ProviderConfig(provider="openrouter", model="main"),
        fallbacks=[ProviderConfig(provider="openrouter", model="backup")],
        circuit_breaker_threshold=threshold,
    ))


@pytest.mark.asyncio
async def test_a_hanging_primary_falls_back_and_opens_the_breaker():
    async def hang(text):
        await asyncio.sleep(30)

    chain = _chain(threshold=2)
    chain.primary.embed = hang
    chain.fallbacks[0].embed = AsyncMock(return_value=[1.0])
    for _ in range(2):
        assert await asyncio.wait_for(chain.embed("x", attempt_timeout=0.02), 5) == [1.0]
    assert chain.breaker.is_open


def test_two_embedding_attempts_fit_in_the_recall_budget():
    from reasoner.core.constants_limits import TIMEOUTS
    from reasoner.core.settings import settings

    assert 2 * TIMEOUTS.EMBEDDING_ATTEMPT < settings.NEURO_RECALL_TIMEOUT_SECONDS


@pytest.mark.asyncio
async def test_a_text_that_is_too_long_is_shortened_and_is_not_an_outage():
    import httpx

    def answer(status: int) -> httpx.HTTPStatusError:
        request = httpx.Request("POST", "http://embed.test")
        return httpx.HTTPStatusError("no", request=request, response=httpx.Response(status, request=request))

    async def limited(text):
        if len(text) > 8000:
            raise answer(400)
        return [1.0]

    chain = _chain()
    chain.primary.embed = limited
    chain.fallbacks[0].embed = AsyncMock(side_effect=AssertionError("fallback used"))
    for _ in range(3):
        assert await chain.embed("x" * 45_000) == [1.0]
    assert chain.breaker.failure_count == 0

    # A 400 on a short text is a real fault, and still counts.
    chain.primary.embed = AsyncMock(side_effect=answer(400))
    chain.fallbacks[0].embed = AsyncMock(return_value=[2.0])
    assert await chain.embed("short") == [2.0]
    assert chain.breaker.failure_count == 1


@pytest.mark.asyncio
async def test_only_a_caller_with_a_budget_gets_the_short_limit(monkeypatch):
    """The recall limit also cut off document chunks, which then got another model's vector."""
    from reasoner.neuro import providers

    async def slow(text):
        await asyncio.sleep(0.1)
        return [1.0]

    monkeypatch.setattr(type(providers.TIMEOUTS), "EMBEDDING_ATTEMPT", 0.01)
    chain = _chain()
    chain.primary.embed = slow
    chain.fallbacks[0].embed = AsyncMock(return_value=[2.0, 2.0])
    assert await chain.embed("chunk") == [1.0]
    assert await chain.embed("query", attempt_timeout=0.01) == [2.0, 2.0]


@pytest.mark.asyncio
async def test_the_shortening_retries_share_one_limit():
    import httpx

    calls = []

    async def refuse(text):
        calls.append(len(text))
        await asyncio.sleep(0.1)
        request = httpx.Request("POST", "http://embed.test")
        raise httpx.HTTPStatusError(
            "no such model", request=request, response=httpx.Response(400, request=request)
        )

    chain = _chain()
    chain.primary.embed = refuse
    chain.fallbacks[0].embed = AsyncMock(return_value=[2.0])
    assert await chain.embed("x" * 60_000, attempt_timeout=0.15) == [2.0]
    assert len(calls) <= 2
    assert chain.breaker.failure_count == 1
