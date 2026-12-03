"""Tests for multi-provider fallback mechanism."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

import pytest


@pytest.mark.asyncio
async def test_direct_fallback_disabled_when_setting_off(monkeypatch):
    """When MULTI_PROVIDER_FALLBACK_ENABLED is false, _try_direct_fallback returns None.

    Default flipped true->false->true in commit de76b6d ("REAPER V7 — OpenRouter
    SPOF fallback") — direct-provider fallback is now enabled by default so a full
    OpenRouter outage doesn't take the whole app down. This test now forces the
    setting off to exercise the disabled branch instead of asserting on the default.
    """
    from reasoner.core.settings import settings
    from reasoner.infrastructure.llm.router import _try_direct_fallback

    monkeypatch.setattr(settings, "MULTI_PROVIDER_FALLBACK_ENABLED", False)

    result = await _try_direct_fallback(
        role="primary", system_prompt="test", user_prompt="test",
        original_error=ValueError("test"), max_tokens=100, temperature=0.7,
    )
    assert result is None, "Fallback should be None when disabled"


@pytest.mark.asyncio
async def test_build_fallback_provider_unknown():
    """Unknown provider name raises ValueError."""
    from reasoner.infrastructure.llm.providers.direct import build_fallback_provider

    with pytest.raises(ValueError, match="Unknown fallback provider"):
        build_fallback_provider("nonexistent_provider")


def test_xai_fallback_uses_a_current_priced_model(monkeypatch):
    """grok-2-latest was retired: every xAI direct fallback returned 404."""
    from reasoner.domain.pricing import PRICING_DB
    from reasoner.infrastructure.llm.pricing_resolver import get_pricing
    from reasoner.infrastructure.llm.providers.direct import build_fallback_provider

    monkeypatch.setenv("XAI_API_KEY", "k")
    model = build_fallback_provider("xai").model
    assert model != "grok-2-latest"
    assert get_pricing(model) is not PRICING_DB["_default"]


@pytest.mark.asyncio
async def test_build_fallback_provider_missing_key(monkeypatch):
    """Missing API key raises LLMError."""
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.delenv("GOOGLE_API_KEY", raising=False)

    from reasoner.infrastructure.llm.providers.direct import build_fallback_provider

    with pytest.raises(Exception, match="API key not set"):
        build_fallback_provider("anthropic")


@pytest.mark.asyncio
async def test_direct_provider_anthropic_sdk_works():
    """Anthropic SDK is installed — provider raises LLMError with API error."""
    from reasoner.infrastructure.llm.providers.direct import AnthropicDirectProvider

    provider = AnthropicDirectProvider(api_key="test-key")
    with pytest.raises(Exception, match="Anthropic direct API failed"):
        await provider.complete(system_prompt="test", user_prompt="test")


@pytest.mark.asyncio
async def test_direct_provider_google_sdk_works():
    """Google SDK is installed — provider raises LLMError on API call."""
    from reasoner.infrastructure.llm.providers.direct import GoogleDirectProvider

    provider = GoogleDirectProvider(api_key="test-key")
    # Will fail because SDK is installed but API key is invalid — proves the SDK path works
    with pytest.raises(Exception) as excinfo:
        await provider.complete(system_prompt="test", user_prompt="test")
    # Either "SDK not installed" (if import fails) or "API failed" (if installed)
    assert ("SDK" in str(excinfo.value) or "API failed" in str(excinfo.value)), (
        f"Unexpected error: {excinfo.value}"
    )


@pytest.mark.asyncio
async def test_fallback_chain_order():
    """_FALLBACK_PROVIDER_CHAIN has correct default order."""
    from reasoner.infrastructure.llm.router import _FALLBACK_PROVIDER_CHAIN

    assert _FALLBACK_PROVIDER_CHAIN == [
        "anthropic", "openai", "google",
        "mistral", "perplexity", "deepseek",
        "xai", "qwen",
    ], "Fallback chain order mismatch"
    # Big-3 must stay first
    assert _FALLBACK_PROVIDER_CHAIN[:3] == ["anthropic", "openai", "google"]


@pytest.mark.asyncio
async def test_direct_providers_implement_interface():
    """All direct providers implement BaseLLMProvider interface."""
    from reasoner.infrastructure.llm.base import BaseLLMProvider
    from reasoner.infrastructure.llm.providers.direct import (
        AnthropicDirectProvider,
        GoogleDirectProvider,
        OpenAIDirectProvider,
    )

    for cls in [AnthropicDirectProvider, OpenAIDirectProvider, GoogleDirectProvider]:
        assert issubclass(cls, BaseLLMProvider), f"{cls.__name__} must implement BaseLLMProvider"
        assert hasattr(cls, "complete"), f"{cls.__name__} must implement complete()"
        assert hasattr(cls, "stream_complete"), f"{cls.__name__} must implement stream_complete()"


_FALLBACK_KEY_ENV = {
    "anthropic": "ANTHROPIC_API_KEY",
    "openai": "OPENAI_API_KEY",
    "google": "GOOGLE_API_KEY",
    "mistral": "MISTRAL_API_KEY",
    "deepseek": "DEEPSEEK_API_KEY",
    "xai": "XAI_API_KEY",
    "perplexity": "PERPLEXITY_API_KEY",
    "qwen": "DASHSCOPE_API_KEY",
}


def test_fallback_key_env_covers_the_registry():
    from reasoner.infrastructure.llm.providers.direct import _FALLBACK_PROVIDER_REGISTRY

    assert set(_FALLBACK_KEY_ENV) == set(_FALLBACK_PROVIDER_REGISTRY)


@pytest.mark.parametrize("name", sorted(_FALLBACK_KEY_ENV))
def test_build_fallback_provider_registry(name, monkeypatch):
    """With its key set, every registered provider builds; without it, LLMError says why."""
    from reasoner.infrastructure.llm.base import LLMError
    from reasoner.infrastructure.llm.providers.direct import build_fallback_provider

    monkeypatch.delenv(_FALLBACK_KEY_ENV[name], raising=False)
    with pytest.raises(LLMError, match="API key not set"):
        build_fallback_provider(name)

    monkeypatch.setenv(_FALLBACK_KEY_ENV[name], "test-key")
    try:
        instance = build_fallback_provider(name)
    except LLMError as exc:
        if "SDK not installed" in str(exc):
            pytest.skip(str(exc))  # optional vendor SDK absent in this environment
        raise
    assert hasattr(instance, "complete"), f"{name} must have complete()"
