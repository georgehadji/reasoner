"""OpenAI-compatible provider implementations (OpenAI, xAI, DeepSeek, Qwen, etc.)."""

from __future__ import annotations

import asyncio
import logging
import os
import threading
from collections.abc import AsyncIterator
from typing import TYPE_CHECKING, Any

import openai

if TYPE_CHECKING:
    import httpx

from reasoner.core.constants import (
    DEFAULT_MAX_RETRIES,
    DEFAULT_MAX_TOKENS,
    DEFAULT_TEMPERATURE,
    TIMEOUTS,
)
from reasoner.core.constants import (
    OPENROUTER_BASE_URL as _OPENROUTER_BASE_URL,
)
from reasoner.core.exceptions import (
    ProviderError,
    ProviderTimeoutError,
    ProviderUnavailableError,
)
from reasoner.infrastructure.llm.base import (
    BaseLLMProvider,
    LLMError,
    config_signature,
    secret_digest,
    translate_http_status,
)
from reasoner.infrastructure.llm.caching import build_messages, extract_cache_usage
from reasoner.infrastructure.llm.utils import _json_response_format

logger = logging.getLogger(__name__)


def _translate(model: str, exc: openai.APIError) -> ProviderError:
    """Translate an OpenAI-SDK exception into the domain's error vocabulary.

    This is the anti-corruption boundary for the OpenRouter lane (P2,
    docs/plans/root-cause-remediation-2026-09-07.md). The domain owns the
    vocabulary; an adapter translates into it here and nowhere else, so no
    caller downstream ever inspects ``status_code`` again.

    ProviderRouter._execute_call recovers from ``ProviderError`` and
    ``TimeoutError``; anything else propagates past the fallback chain to the
    phase. Nothing here used to translate at all, so every SDK error escaped
    it. Observed on a live run: OpenRouter routed ``nousresearch/hermes-4-70b``
    to Nebius, which answered ``404 ... The model NousResearch/Hermes-4-70B
    does not exist``, and the destructive perspective was dropped from the run
    with no fallback attempted, silently reducing cross-lab diversity from four
    voices to three.

    ``openai.APITimeoutError`` is not a builtin ``TimeoutError`` (it descends
    from ``APIConnectionError``), so SDK timeouts escaped the router's timeout
    branch for the same reason and are covered here too.

    The 402 mapping used to live in ``base.complete_with_retry``, which read
    ``getattr(exc, "status_code")``. That branch had been dead since this
    function started wrapping SDK errors: the wrapper carried no status_code,
    so a credit exhaustion reached the pipeline as an unclassified LLMError.
    Translating at the boundary is what makes the mapping reachable again.
    """
    status = getattr(exc, "status_code", None)
    label = f"HTTP {status}" if status else type(exc).__name__
    detail = f"{model} call failed ({label}): {exc}"

    by_status = translate_http_status(status, detail, model)
    if by_status is not None:
        return by_status
    if isinstance(exc, openai.APITimeoutError):
        return ProviderTimeoutError(detail)
    if isinstance(exc, openai.APIConnectionError):
        return ProviderUnavailableError(detail)
    # Residual: the SDK gave us nothing to classify on. Still a ProviderError,
    # so the router's fallback chain still fires.
    return LLMError(detail)


class OpenAICompatibleProvider(BaseLLMProvider):
    # Shared connection pool (httpx client) across all instances for performance
    _shared_pool: httpx.AsyncClient | None = None
    _pool_lock: asyncio.Lock | None = None
    _pool_init_lock: threading.Lock | None = None
    _pool_closed: bool = False

    @classmethod
    def shared_pool(cls) -> httpx.AsyncClient | None:
        """Return the process-wide httpx pool, creating it on first use (thread-safe).

        Also used by the direct fallback lane, so its calls reuse warm
        connections instead of paying a TCP+TLS handshake each.
        """
        with cls._init_lock():
            if cls._shared_pool is None:
                # Reset closed flag if we're recreating the pool
                cls._pool_closed = False
                try:
                    import httpx
                    # Create HTTP client with connection pooling
                    cls._shared_pool = httpx.AsyncClient(
                        limits=httpx.Limits(
                            max_keepalive_connections=20,
                            max_connections=100,
                            keepalive_expiry=120.0,
                        ),
                        timeout=httpx.Timeout(TIMEOUTS.HTTP_TOTAL, connect=TIMEOUTS.HTTP_CONNECT),
                    )
                except ImportError:
                    # Fallback: if httpx is not available, AsyncOpenAI will create its own pool
                    pass
            return cls._shared_pool

    @classmethod
    def _init_lock(cls) -> threading.Lock:
        if cls._pool_init_lock is None:
            cls._pool_init_lock = threading.Lock()
        return cls._pool_init_lock

    @classmethod
    async def close_shared_pool(cls) -> None:
        """
        Close the shared HTTP connection pool.
        Should be called during application shutdown to prevent resource leaks.
        Thread-safe: uses lock to prevent concurrent close attempts.
        """
        if cls._pool_lock is None:
            cls._pool_lock = asyncio.Lock()

        async with cls._pool_lock:
            if cls._pool_closed:
                return  # Already closed
            # Detach and mark closed in one step, under the lock shared_pool()
            # takes: a pool created in between was left marked closed.
            with cls._init_lock():
                pool, cls._shared_pool = cls._shared_pool, None
                cls._pool_closed = True
            if pool is not None:
                try:
                    await pool.aclose()
                    logger.info("Shared HTTP connection pool closed successfully")
                except Exception as e:
                    logger.error(f"Error closing shared HTTP pool: {e}")
            # Don't reset _pool_lock - keep it for potential future use

    def __init__(
        self,
        model: str,
        api_key: str | None = None,
        base_url: str | None = None,
        max_retries: int = DEFAULT_MAX_RETRIES,
        extra_body: dict[str, Any] | None = None,
        http_client: openai.AsyncOpenAI | None = None,
        default_headers: dict[str, str] | None = None,
    ) -> None:
        super().__init__(model, max_retries)
        self.extra_body = extra_body or {}

        # Routing identity, snapshotted here and never recomputed.
        #
        #  * ``extra_body`` is captured now, from the *configured* value: the
        #    router overwrites the live attribute in place for the duration of
        #    a call (ProviderRouter._call_with_circuit), so deriving the
        #    identity from it later would observe a transient value.
        #  * ``base_url``/``api_key`` are captured because they vanish into
        #    ``self.client`` below and are unrecoverable afterwards. Without
        #    them two tenants' BYOK providers for the same model share one
        #    identity and one would be served the other's client.
        self._routing_identity = "::".join((
            type(self).__name__,
            model,
            base_url or "-",
            secret_digest(api_key),
            config_signature(self.extra_body),
            # A caller-supplied client carries its own credentials and
            # transport, none of which are inspectable here; keep such
            # providers distinct rather than risk conflating them.
            f"client:{id(http_client)}" if http_client is not None else "-",
        ))

        # Prompt-cache breakpoints are opt-out; providers that cache
        # automatically are unaffected either way.
        from reasoner.core.settings import settings
        self.prompt_cache_enabled: bool = settings.PROMPT_CACHE_ENABLED
        # Populated from the response when the provider reports cache usage.
        self.last_cache_read_tokens: int = 0
        self.last_cache_write_tokens: int = 0
        # Per-call usage counters, declared here rather than on OpenRouterProvider
        # alone: build_provider() returns a *bare* OpenAICompatibleProvider for the
        # xAI-direct, DeepSeek-direct and Ollama lanes. Without these attributes
        # _record_usage's hasattr guards silently no-op and ProviderRouter._build_metadata
        # omits the keys entirely, so those lanes reported zero tokens — which also
        # disables LLMExecutor's "estimate cost from token counts" fallback and bills
        # the run at $0.
        self.last_input_tokens: int = 0
        self.last_output_tokens: int = 0
        self.last_cost_usd: float = 0.0
        self.last_finish_reason: str = "stop"

        # If a pre-configured OpenAI client is provided, use it directly
        if http_client is not None:
            self.client = http_client
            return

        # Create a dedicated OpenAI wrapper for this specific key/URL,
        # but share the underlying connection pool.
        client_kwargs: dict[str, Any] = {
            "api_key": (api_key or "missing").strip(),
            "base_url": base_url,
            "http_client": OpenAICompatibleProvider.shared_pool(),
            # The router/complete_with_retry own retries; SDK retries stacked
            # a hidden 3x on every call and bypassed the circuit breaker.
            "max_retries": 0,
        }
        if default_headers:
            client_kwargs["default_headers"] = default_headers
        self.client = openai.AsyncOpenAI(**client_kwargs)

    async def stream_complete(
        self,
        system_prompt: str,
        user_prompt: str,
        max_tokens: int = DEFAULT_MAX_TOKENS,
        temperature: float = DEFAULT_TEMPERATURE,
    ) -> AsyncIterator[str]:
        # Simple stream implementation wrapping the underlying client
        kwargs: dict[str, Any] = {
            "model": self.model,
            "messages": build_messages(
                system_prompt, user_prompt, self.model,
                enabled=self.prompt_cache_enabled,
            ),
            "stream": True,
        }
        # Mirror complete(): direct OpenAI endpoints need max_completion_tokens.
        budget = self._effective_max_tokens(max_tokens)
        if self._uses_completion_tokens():
            kwargs["max_completion_tokens"] = budget
        else:
            kwargs["max_tokens"] = budget
        # Honour the fixed-temperature denylist here too — streaming previously
        # sent temperature unconditionally, which 400s on those models.
        if self._supports_temperature() and temperature != 1.0:
            kwargs["temperature"] = temperature
        # extra_body carries the per-phase reasoning effort injected by
        # LLMExecutor and OpenRouter usage accounting. Dropping it here made
        # every streaming call fall back to the model's default effort —
        # silently spending more tokens than the phase config asked for.
        if self.extra_body:
            kwargs["extra_body"] = self._effective_extra_body()

        # `AsyncCompletions.create` is an `async def`: without the await this is
        # `async with <coroutine>`, which raises TypeError before a single byte
        # is streamed. Every real streaming call failed; the pre-existing unit
        # test stubbed `create` as a *sync* function returning an async context
        # manager, which is not the SDK's shape, so it never saw this.
        try:
            stream = await self.client.chat.completions.create(**kwargs)
        except openai.APIError as exc:
            raise _translate(self.model, exc) from exc
        async with stream as response:
            async for chunk in response:
                if not chunk.choices:
                    continue
                # Only the final chunk of a stream carries a non-null
                # finish_reason; earlier chunks leave it None, so this
                # naturally lands on the terminal value.
                if chunk.choices[0].finish_reason:
                    self.last_finish_reason = chunk.choices[0].finish_reason
                if chunk.choices[0].delta.content:
                    yield chunk.choices[0].delta.content

    # Substrings identifying models that REJECT a custom temperature (fixed at
    # 1.0 internally). Authoritative as of Jun 2026 OpenRouter capability data
    # (supported_parameters lacks "temperature"). This is a denylist: every
    # other model is assumed to accept temperature, so newly added models get
    # their tuned per-phase temperature by default instead of silently losing it.
    #
    #   OpenAI GPT-4/GPT-5/o-series + codex .... reasoning/fixed-temp
    #   anthropic claude-opus, claude-fable ..... fixed-temp premium tiers
    #   openrouter/pareto-code .................. fixed-temp router
    # Note: gpt-oss-* DOES accept temperature and is intentionally not matched.
    _FIXED_TEMPERATURE_MARKERS = (
        "gpt-4", "gpt-5",          # openai/gpt-4o-mini, all gpt-5.x (+ codex/mini/nano/pro)
        "/o1", "/o3", "/o4",       # openai o-series via OpenRouter
        "claude-opus", "claude-fable",
        "pareto-code",
    )

    def _effective_extra_body(self) -> dict[str, Any]:
        """``extra_body`` with ``reasoning.effort`` clamped to this model.

        The per-phase effort is chosen by ``LLMExecutor`` before routing, so it
        cannot account for the model the router actually lands on. This is the
        first point where the served model is known for certain. Same shape of
        per-model correction as :meth:`_supports_temperature`, applied to the
        other reasoning knob.
        """
        from reasoner.infrastructure.llm.reasoning_effort import clamp_extra_body

        return clamp_extra_body(self.model, self.extra_body) or {}

    def _effective_max_tokens(self, max_tokens: int) -> int:
        """``max_tokens`` raised to leave room for content after reasoning.

        Reasoning tokens are billed as output tokens and are taken first, so a
        budget sized for the visible reply alone yields an empty one. Same kind
        of per-model correction as :meth:`_effective_extra_body`, applied to the
        budget rather than the effort — and applied here because this is the
        first point at which the served model is known for certain.
        """
        from reasoner.infrastructure.llm.reasoning_effort import floor_max_tokens

        reasoning = self._effective_extra_body().get("reasoning")
        effort = reasoning.get("effort") if isinstance(reasoning, dict) else None
        return floor_max_tokens(self.model, max_tokens, effort)

    def _supports_temperature(self) -> bool:
        """True when the model accepts a custom ``temperature`` parameter."""
        m = self.model.lower()
        # Direct (non-OpenRouter) OpenAI models: bare gpt-/o-series prefixes.
        if m.startswith(("gpt-", "o1", "o3", "o4")):
            return False
        return not any(marker in m for marker in self._FIXED_TEMPERATURE_MARKERS)

    def _record_usage(self, usage: Any) -> None:
        """Record token, cache and cost counters from an API response's usage object."""
        if usage is None:
            return
        if hasattr(self, "last_input_tokens"):
            self.last_input_tokens = getattr(usage, "prompt_tokens", 0) or 0
        if hasattr(self, "last_output_tokens"):
            self.last_output_tokens = getattr(usage, "completion_tokens", 0) or 0

        cache = extract_cache_usage(usage)
        self.last_cache_read_tokens = cache["cache_read_tokens"]
        self.last_cache_write_tokens = cache["cache_write_tokens"]
        if cache["cache_read_tokens"]:
            logger.debug(
                "[CACHE] %s served %d prompt tokens from provider cache",
                self.model, cache["cache_read_tokens"],
            )

        # OpenRouter reports the real charge when usage accounting is enabled.
        # Without it, last_cost_usd is left alone so callers fall back to the
        # pricing.py estimate.
        cost = getattr(usage, "cost", None)
        if cost is not None and hasattr(self, "last_cost_usd"):
            self.last_cost_usd = float(cost)

    def _empty_choices(self) -> ProviderUnavailableError:
        """The error for a reply with no choices; a filtered prompt is still billed."""
        exc = ProviderUnavailableError(
            f"Provider returned empty choices (model={self.model}; possible content filtering)"
        )
        exc.usage_recorded = True
        return exc

    def _uses_completion_tokens(self) -> bool:
        """True for direct OpenAI endpoints that require ``max_completion_tokens``."""
        return self.model.lower().startswith(("gpt-", "o1", "o3", "o4"))

    async def complete(
        self,
        system_prompt: str,
        user_prompt: str,
        max_tokens: int = 2048,
        temperature: float = 0.7,
    ) -> str:
        kwargs: dict[str, Any] = {
            "model": self.model,
            "messages": build_messages(
                system_prompt, user_prompt, self.model,
                enabled=self.prompt_cache_enabled,
            ),
        }
        # Direct OpenAI endpoints use max_completion_tokens; everything else
        # (including OpenRouter-routed OpenAI models) accepts max_tokens.
        budget = self._effective_max_tokens(max_tokens)
        if self._uses_completion_tokens():
            kwargs["max_completion_tokens"] = budget
        else:
            kwargs["max_tokens"] = budget
        # Send temperature only to models that accept it, and only when it
        # differs from the model default (1.0) to avoid wasted tokens/errors.
        if self._supports_temperature() and temperature != 1.0:
            kwargs["temperature"] = temperature

        if self.extra_body:
            kwargs["extra_body"] = self._effective_extra_body()
        response_format = _json_response_format(self.model, system_prompt, user_prompt)
        if response_format is not None:
            kwargs["response_format"] = response_format

        # Outer layer translates SDK errors so the router's fallback chain can
        # see them; the inner block keeps the existing response_format retry.
        try:
            try:
                response = await self.client.chat.completions.create(**kwargs)
            except Exception as exc:
                # Safe fallback: if Perplexity rejects the structured output envelope, retry once
                # without response_format instead of failing the whole phase.
                if response_format is not None:
                    message = str(exc).lower()
                    # OpenRouter 404s "Filter by Parameters" when no host supports
                    # response_format (e.g. Llama 4 Scout on DeepInfra).
                    if (
                        getattr(exc, "status_code", None) == 400
                        or "response_format" in message
                        or "json_schema" in message
                        or "filter by parameters" in message
                    ):
                        logger.warning(
                            "Structured outputs rejected by model '%s' — retrying without response_format",
                            self.model,
                        )
                        kwargs.pop("response_format", None)
                        response = await self.client.chat.completions.create(**kwargs)
                    else:
                        raise
                else:
                    raise
        except openai.APIError as exc:
            raise _translate(self.model, exc) from exc
        # Track token, cache and cost usage when available (OpenRouter, OpenAI, etc.)
        self._record_usage(getattr(response, "usage", None))
        if not response.choices:
            raise self._empty_choices()
        # finish_reason == "length" is the only signal that separates a response
        # cut off at max_tokens from a complete one once content collapses to a
        # string. Only stream_complete()/call_with_tools() recorded it, so every
        # non-streaming call — i.e. the whole pipeline — reported a stale "stop"
        # and LLMExecutor._retry_after_truncation could never fire.
        self.last_finish_reason = response.choices[0].finish_reason or "stop"
        return response.choices[0].message.content or ""

    def supports_tools(self) -> bool:
        return True

    async def call_with_tools(
        self,
        system_prompt: str,
        user_prompt: str,
        tools: list[dict[str, Any]],
        max_tokens: int = 2048,
        temperature: float = 0.7,
    ) -> tuple[str, list[dict[str, Any]]]:
        import json
        kwargs: dict[str, Any] = {
            "model": self.model,
            "messages": build_messages(
                system_prompt, user_prompt, self.model,
                enabled=self.prompt_cache_enabled,
            ),
            "tools": tools,
        }
        budget = self._effective_max_tokens(max_tokens)
        if self._uses_completion_tokens():
            kwargs["max_completion_tokens"] = budget
        else:
            kwargs["max_tokens"] = budget

        if self._supports_temperature() and temperature != 1.0:
            kwargs["temperature"] = temperature

        if self.extra_body:
            kwargs["extra_body"] = self._effective_extra_body()

        try:
            response = await self.client.chat.completions.create(**kwargs)
        except openai.APIError as exc:
            raise _translate(self.model, exc) from exc
        # Track token, cache and cost usage when available
        self._record_usage(getattr(response, "usage", None))
        if not response.choices:
            raise self._empty_choices()

        choice = response.choices[0]
        self.last_finish_reason = choice.finish_reason or "stop"
        message = choice.message
        content = message.content or ""
        tool_calls_out = []
        if message.tool_calls:
            for tc in message.tool_calls:
                args = {}
                try:
                    if tc.function.arguments:
                        args = json.loads(tc.function.arguments)
                except Exception:
                    pass
                tool_calls_out.append({
                    "id": tc.id,
                    "name": tc.function.name,
                    "arguments": args,
                })

        return content, tool_calls_out


class OpenRouterProvider(OpenAICompatibleProvider):
    """
    OpenRouter provider — unified access to 346+ models through single API key.
    https://openrouter.ai/docs

    OpenRouter's API is OpenAI-compatible, so we extend OpenAICompatibleProvider
    with OpenRouter-specific base URL and optional features.

    Includes cost tracking based on actual token usage.
    """

    OPENROUTER_BASE_URL = _OPENROUTER_BASE_URL

    def __init__(
        self,
        model: str,
        api_key: str | None = None,
        max_retries: int = DEFAULT_MAX_RETRIES,
        extra_body: dict[str, Any] | None = None,
    ) -> None:
        # OpenRouter requires identification headers for every request.
        from reasoner.core.settings import settings
        default_headers: dict[str, str] = {}
        if settings.OPENROUTER_HTTP_REFERER:
            default_headers["HTTP-Referer"] = settings.OPENROUTER_HTTP_REFERER
        if settings.OPENROUTER_APP_TITLE:
            default_headers["X-Title"] = settings.OPENROUTER_APP_TITLE

        # Usage accounting returns the real charge plus prompt_tokens_details
        # (cached_tokens / cache_write_tokens), which is how provider-side cache
        # hits become visible. Without it OpenRouter omits both.
        merged_extra_body: dict[str, Any] = {"usage": {"include": True}, **(extra_body or {})}

        super().__init__(
            model=model,
            api_key=api_key or os.environ.get("OPENROUTER_API_KEY", ""),
            base_url=self.OPENROUTER_BASE_URL,
            max_retries=max_retries,
            extra_body=merged_extra_body,
            default_headers=default_headers,
        )
        # Cost tracking
        self.last_input_tokens: int = 0
        self.last_output_tokens: int = 0
        self.last_cost_usd: float = 0.0
        self.last_finish_reason: str = "stop"
