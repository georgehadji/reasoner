"""Direct API provider wrappers for multi-provider fallback.

Wraps the official SDKs for Anthropic, OpenAI, and Google Gemini
with the BaseLLMProvider interface. Used by ProviderRouter when
OpenRouter fails and MULTI_PROVIDER_FALLBACK_ENABLED is true.
"""

from __future__ import annotations

import logging
from typing import Any

from reasoner.core import model_policy
from reasoner.core.constants import DEFAULT_MAX_TOKENS, DEFAULT_TEMPERATURE
from reasoner.core.constants_limits import TIMEOUTS
from reasoner.core.exceptions import ProviderError
from reasoner.infrastructure.llm.base import (
    BaseLLMProvider,
    LLMError,
    translate_http_status,
)


def _translate(model: str, prefix: str, exc: Exception) -> ProviderError:
    """Anti-corruption boundary for the direct-provider lanes (P2).

    These four lanes wrap four different SDKs -- anthropic, openai, google-genai
    and raw httpx -- so the only thing they reliably share is an HTTP status,
    exposed either as ``exc.status_code`` (the two SDKs that subclass their own
    APIError) or ``exc.response.status_code`` (httpx.HTTPStatusError). Whatever
    the status cannot classify stays an ``LLMError``, which is still a
    ``ProviderError`` and so still reaches the router's fallback chain.

    Before this, every failure here became a bare LLMError, so a 402 through a
    direct lane was indistinguishable from a malformed response.
    """
    status = getattr(exc, "status_code", None)
    if status is None:
        status = getattr(getattr(exc, "response", None), "status_code", None)
    detail = f"{prefix}: {exc}"
    return translate_http_status(status, detail, model) or LLMError(detail)

logger = logging.getLogger(__name__)


class AnthropicDirectProvider(BaseLLMProvider):
    """Direct Anthropic API provider (uses anthropic SDK)."""

    def __init__(self, api_key: str | None = None, model: str = "claude-sonnet-5"):
        super().__init__(model)
        self._api_key = api_key

    async def complete(
        self,
        system_prompt: str,
        user_prompt: str,
        max_tokens: int = DEFAULT_MAX_TOKENS,
        temperature: float = DEFAULT_TEMPERATURE,
    ) -> str:
        try:
            from anthropic import AsyncAnthropic

            from reasoner.core.settings import settings
            from reasoner.infrastructure.llm.caching import breakpoint_marker, is_cacheable

            # Anthropic only caches behind an explicit breakpoint. Below the
            # minimum cacheable prefix the marker is a documented no-op, so it
            # is only worth the structured-block payload for large prompts.
            system: Any = system_prompt
            if settings.PROMPT_CACHE_ENABLED and is_cacheable(system_prompt):
                system = [{
                    "type": "text",
                    "text": system_prompt,
                    "cache_control": breakpoint_marker(self.model),
                }]

            # `async with`: a fallback provider is built fresh per call
            # (_try_direct_fallback), and each SDK client owns an httpx
            # connection pool. Leaving it unclosed leaks a pool per call on
            # exactly the path that only runs during an upstream outage —
            # i.e. when call volume through it is highest.
            # No `temperature`: anthropic SDK 2.x sends API version 2026-10-21,
            # which removed sampling parameters (passing one is a TypeError
            # before any request is made), and this lane's Claude models accept
            # only the default anyway. The argument stays in the signature for
            # the BaseLLMProvider interface.
            async with AsyncAnthropic(
                api_key=self._api_key, timeout=TIMEOUTS.LLM_CALL, max_retries=0
            ) as client:
                response = await client.messages.create(
                    model=self.model,
                    max_tokens=max_tokens,
                    system=system,
                    messages=[{"role": "user", "content": user_prompt}],
                )
            # Real usage, for the router: input_tokens excludes cached tokens,
            # and a 1h cache write costs 2x, which a length estimate misses.
            usage = getattr(response, "usage", None)
            if usage is not None:
                read = getattr(usage, "cache_read_input_tokens", 0) or 0
                write = getattr(usage, "cache_creation_input_tokens", 0) or 0
                self.last_input_tokens = (usage.input_tokens or 0) + read + write
                self.last_output_tokens = usage.output_tokens or 0
                self.last_cache_read_tokens = read
                self.last_cache_write_tokens = write
            # Current Claude models think by default, so content[0] can be a
            # thinking block; the answer is the text blocks.
            return "".join(b.text for b in response.content if b.type == "text")
        except ImportError as exc:
            raise LLMError("anthropic SDK not installed. pip install anthropic") from exc
        except Exception as e:
            raise _translate(self.model, "Anthropic direct API failed", e) from e

    async def stream_complete(
        self,
        system_prompt: str,
        user_prompt: str,
        max_tokens: int = DEFAULT_MAX_TOKENS,
        temperature: float = DEFAULT_TEMPERATURE,
    ) -> Any:  # AsyncIterator[str]
        raise NotImplementedError("Streaming not supported for fallback providers")


class OpenAIDirectProvider(BaseLLMProvider):
    """Direct OpenAI API provider (uses openai SDK, not via OpenRouter)."""

    def __init__(self, api_key: str | None = None, model: str = "gpt-5.5"):
        super().__init__(model)
        self._api_key = api_key

    async def complete(
        self,
        system_prompt: str,
        user_prompt: str,
        max_tokens: int = DEFAULT_MAX_TOKENS,
        temperature: float = DEFAULT_TEMPERATURE,
    ) -> str:
        try:
            import openai

            from reasoner.infrastructure.llm.providers.openai_compat import (
                OpenAICompatibleProvider as _Compat,
            )
            # The default model here is gpt-5.5, and direct OpenAI endpoints
            # reject `max_tokens` (they want `max_completion_tokens`) and reject
            # a custom `temperature` on the gpt-5/o-series. Both facts are
            # already encoded in _Compat; reuse them rather than restating them.
            probe = _Compat.__new__(_Compat)
            probe.model = self.model
            kwargs: dict[str, Any] = {
                "model": self.model,
                "messages": [
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": user_prompt},
                ],
            }
            if probe._uses_completion_tokens():
                kwargs["max_completion_tokens"] = max_tokens
            else:
                kwargs["max_tokens"] = max_tokens
            if probe._supports_temperature():
                kwargs["temperature"] = temperature
            # See AnthropicDirectProvider.complete on why this is a context manager.
            async with openai.AsyncOpenAI(
                api_key=self._api_key, timeout=TIMEOUTS.LLM_CALL, max_retries=0
            ) as client:
                response = await client.chat.completions.create(**kwargs)
            return response.choices[0].message.content or ""
        except Exception as e:
            raise _translate(self.model, "OpenAI direct API failed", e) from e

    async def stream_complete(
        self,
        system_prompt: str,
        user_prompt: str,
        max_tokens: int = DEFAULT_MAX_TOKENS,
        temperature: float = DEFAULT_TEMPERATURE,
    ) -> Any:
        raise NotImplementedError("Streaming not supported for fallback providers")


class GoogleDirectProvider(BaseLLMProvider):
    """Direct Google Gemini API provider (uses google-genai SDK)."""

    def __init__(self, api_key: str | None = None, model: str = "gemini-3.5-flash"):
        super().__init__(model)
        self._api_key = api_key

    async def complete(
        self,
        system_prompt: str,
        user_prompt: str,
        max_tokens: int = DEFAULT_MAX_TOKENS,
        temperature: float = DEFAULT_TEMPERATURE,
    ) -> str:
        try:
            import google.genai as genai
            # google-genai has no `genai.aio` module: the async surface is
            # `Client(...).aio`. The old `genai.aio.Client(...)` raised
            # AttributeError on every call, which the except below turned into
            # a generic LLMError — so this fallback lane was permanently dead
            # and just cost the chain one provider's timeout. The client owns
            # no closable transport, so it needs no context manager.
            client = genai.Client(
                api_key=self._api_key,
                http_options={"timeout": int(TIMEOUTS.LLM_CALL * 1000)},
            )
            response = await client.aio.models.generate_content(
                model=self.model,
                contents=f"{system_prompt}\n\n{user_prompt}",
                config={"max_output_tokens": max_tokens, "temperature": temperature},
            )
            return response.text or ""
        except ImportError as exc:
            raise LLMError("google-genai SDK not installed. pip install google-genai") from exc
        except Exception as e:
            raise _translate(self.model, "Google direct API failed", e) from e

    async def stream_complete(
        self,
        system_prompt: str,
        user_prompt: str,
        max_tokens: int = DEFAULT_MAX_TOKENS,
        temperature: float = DEFAULT_TEMPERATURE,
    ) -> Any:
        raise NotImplementedError("Streaming not supported for fallback providers")


class OpenAICompatibleDirectProvider(BaseLLMProvider):
    """Generic provider for OpenAI-compatible APIs (DeepSeek, Mistral, xAI, Perplexity, Qwen).

    Uses httpx to call the chat completions endpoint directly — no SDK dependency.
    """

    def __init__(self, api_key: str, model: str, base_url: str):
        super().__init__(model)
        self._api_key = api_key
        self._base_url = base_url.rstrip("/")

    async def complete(
        self,
        system_prompt: str,
        user_prompt: str,
        max_tokens: int = DEFAULT_MAX_TOKENS,
        temperature: float = DEFAULT_TEMPERATURE,
    ) -> str:
        import json

        import httpx

        from reasoner.infrastructure.llm.providers.openai_compat import OpenAICompatibleProvider
        payload = {
            "model": self.model,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
            "max_tokens": max_tokens,
            "temperature": temperature,
        }
        try:
            # Shared pool: warm connections instead of a TCP+TLS handshake per call.
            # The pool's own timeout is the primary lane's, so pass this lane's.
            client = OpenAICompatibleProvider.shared_pool()
            resp = await client.post(
                f"{self._base_url}/chat/completions",
                headers={
                    "Authorization": f"Bearer {self._api_key}",
                    "Content-Type": "application/json",
                },
                content=json.dumps(payload),
                timeout=httpx.Timeout(TIMEOUTS.LLM_CALL, connect=10.0),
            )
            resp.raise_for_status()
            data = resp.json()
            return data["choices"][0]["message"]["content"] or ""
        except Exception as e:
            raise _translate(self.model, f"{self.model} direct API failed", e) from e

    async def stream_complete(self, *args, **kwargs) -> Any:
        raise NotImplementedError("Streaming not supported for fallback providers")


_FALLBACK_PROVIDER_REGISTRY: dict[str, type[BaseLLMProvider]] = {
    "anthropic": AnthropicDirectProvider,
    "openai": OpenAIDirectProvider,
    "google": GoogleDirectProvider,
    "mistral": OpenAICompatibleDirectProvider,
    "deepseek": OpenAICompatibleDirectProvider,
    "xai": OpenAICompatibleDirectProvider,
    "perplexity": OpenAICompatibleDirectProvider,
    "qwen": OpenAICompatibleDirectProvider,
}

def build_fallback_provider(name: str) -> BaseLLMProvider:
    """Build a fallback provider by name."""
    import os

    cls = _FALLBACK_PROVIDER_REGISTRY.get(name)
    if cls is None:
        raise ValueError(f"Unknown fallback provider: {name}. Options: {list(_FALLBACK_PROVIDER_REGISTRY.keys())}")

    # Built here, not through registry.build_provider, so it needs its own check.
    bloc = model_policy.bloc_of_vendor(name)
    if not model_policy.is_allowed(bloc):
        raise model_policy.ModelNotAllowedError(
            f"Fallback provider {name!r} (bloc {bloc}) is not allowed in this run"
        )

    # Map provider name → env var for API key
    key_env = {
        "anthropic": "ANTHROPIC_API_KEY",
        "openai": "OPENAI_API_KEY",
        "google": "GOOGLE_API_KEY",
        "mistral": "MISTRAL_API_KEY",
        "deepseek": "DEEPSEEK_API_KEY",
        "xai": "XAI_API_KEY",
        "perplexity": "PERPLEXITY_API_KEY",
        "qwen": "DASHSCOPE_API_KEY",
    }
    api_key = os.environ.get(key_env[name], "")

    if not api_key:
        raise LLMError(f"{name} API key not set. Set {key_env[name]} environment variable.")

    # Provider-specific config (base URL + default model) for OpenAI-compatible providers
    _provider_config = {
        "mistral": {
            "base_url": "https://api.mistral.ai/v1",
            "model": "mistral-large-latest",
        },
        "deepseek": {
            "base_url": "https://api.deepseek.com/v1",
            "model": "deepseek-chat",
        },
        "xai": {
            "base_url": "https://api.x.ai/v1",
            # grok-2-latest was retired (404). grok-4.3 is the cheapest current
            # general Grok, and the registry prices it (x-ai/grok-4.3).
            "model": "grok-4.3",
        },
        "perplexity": {
            "base_url": "https://api.perplexity.ai",
            "model": "sonar-pro",
        },
        "qwen": {
            "base_url": "https://dashscope.aliyuncs.com/compatible-mode/v1",
            "model": "qwen-max",
        },
    }

    if cls is OpenAICompatibleDirectProvider:
        cfg = _provider_config.get(name, {})
        return cls(
            api_key=api_key,
            base_url=cfg.get("base_url", "https://api.openai.com/v1"),
            model=cfg.get("model", name),
        )

    return cls(api_key=api_key)
