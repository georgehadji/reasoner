"""
LLM Executor — infrastructure concern extracted from ReasonerPipeline.

Responsible for:
  - Temperature resolution from phase_configs
  - Token-aware cache lookup and storage
  - Router delegation (ProviderRouter.call)
  - Cost and token accumulation into PipelineState
  - Prompt compression for code-heavy contexts
  - Quality-gated cascading with fail-fast heuristics
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import re
import time  # Ensure time is imported once
from typing import Any, ClassVar

from reasoner.core import cache_scope
from reasoner.core.constants import (
    TRUNCATION_RETRY_MAX_TOKENS,
    get_token_budget,
)
from reasoner.core.degrade import degraded

# New imports for event emission
from reasoner.core.events.domain_events import PipelineEventType, make_event
from reasoner.core.events.ports import EventPublisher
from reasoner.core.exceptions import ProviderError, is_run_fatal
from reasoner.core.temperatures import PHASE_TEMPERATURES
from reasoner.domain.pipeline_state import PipelineState, event_aggregate_id
from reasoner.infrastructure.llm.caching import user_cache_prefix
from reasoner.infrastructure.llm.router import ProviderRouter
from reasoner.infrastructure.llm.utils import _requests_strict_json

# get_event_bus imported lazily inside methods to avoid circular import with api/__init__.py

logger = logging.getLogger(__name__)


def pipeline_token_cache() -> Any:
    """The process token cache ReasonerPipeline hands to its executor.

    Built here rather than in application/pipeline.py, which imported
    ``reasoner.token_cache`` (a shim over infrastructure) to do it, an
    application -> infrastructure edge contract 2 never saw (audit 8, WS1-3).
    Same configuration as before: the singleton is configured by its first
    caller, and pipeline.py still calls this at import.
    """
    from reasoner.infrastructure.token_cache import get_token_cache

    return get_token_cache(max_tokens=1_000_000, ttl_seconds=3600, cache_dir="cache/tokens")


def _get_event_bus() -> EventPublisher:
    """Lazy import to avoid circular dependency with api/__init__.py."""
    from reasoner.application.event_bus.bus import get_event_bus
    return get_event_bus()


def _raise_provider_cause(raw: Any) -> None:
    """Re-raise the provider error behind a degraded response, if it has one.

    A RuntimeError built from ``raw.error`` hides the type, so the runner's
    is_run_fatal never saw a 402 and is_retryable never saw a 429: a run out
    of credit ground through every phase and reported success.
    """
    if isinstance(getattr(raw, "cause", None), ProviderError):
        raise raw.cause

# Regex for fenced code blocks inside prompts
_CODE_FENCE_RE = re.compile(r"```(\w+)?\n(.*?)\n```", re.DOTALL)


def _fold_spend(into: dict[str, Any], *others: dict[str, Any]) -> None:
    """Add other billed calls' spend to *into*, pricing each call on its own.

    Summing raw cost_usd lost any call that reported none: the total was > 0,
    so its tokens were never estimated. Each call's discarded_* spend is priced
    into its own cost here, then dropped so call_cost_usd does not add it again.
    """
    from reasoner.infrastructure.llm.pricing_resolver import call_cost_usd

    calls = [into, *(m for m in others if m)]
    cost = sum(call_cost_usd(m) for m in calls)
    for key in ("input_tokens", "output_tokens"):
        into[key] = sum(m.get(key, 0) or 0 for m in calls)
    for key in ("discarded_cost_usd", "discarded_input_tokens", "discarded_output_tokens"):
        into.pop(key, None)
    into["cost_usd"] = cost


def _record_truncation(role: str, model: str) -> None:
    """Best-effort Prometheus counter for a finish_reason="length" response.

    Never allowed to break the call it is observing — a metrics backend being
    unreachable must not fail the phase.
    """
    try:
        from reasoner.infrastructure.metrics import TRUNCATED_RESPONSES
        TRUNCATED_RESPONSES.labels(phase=role, model=model).inc()
    except Exception:
        logger.debug("Failed to record truncation metric", exc_info=True)

# P1.9: monthly spend totals live in infrastructure.llm.spend_tracker, keyed
# by billing subject (user id) rather than conversation.


class LLMExecutor:
    """
    Stateless (per-call) infrastructure adapter that wraps ProviderRouter with
    token-aware caching and cost tracking.

    Extracted from ReasonerPipeline._call_llm_cached to isolate LLM execution
    concerns from phase-sequencing concerns.
    """

    def __init__(
        self,
        router: ProviderRouter,
        phase_configs: dict,
        token_cache: Any | None,
        caching_enabled: bool,
        cascading_routing: dict[str, list[str]] | None = None,
        cascading_quality_check: bool = True,
        prompt_compression: bool = False,
        event_publisher: EventPublisher | None = None,
    ) -> None:
        self.router = router
        self.phase_configs = phase_configs
        self._token_cache = token_cache
        self._caching_enabled = caching_enabled
        self.cascading_routing = cascading_routing or {}
        self.cascading_quality_check = cascading_quality_check
        self.prompt_compression = prompt_compression
        self._event_publisher = event_publisher
        self._token_lock = asyncio.Lock()  # C1: guard parallel token accumulation

    async def execute(
        self,
        role: str,
        system_prompt: str,
        user_prompt: str,
        state: PipelineState,
        phase_key: str | None = None,
        **kwargs: Any,
    ) -> tuple[str, dict[str, Any]]:
        """
        Call the LLM with token-aware caching and cost tracking.

        - Resolves temperature from phase_configs unless already provided.
        - Checks cache before hitting the router (cache hit = 0 cost).
        - Accumulates token usage and cost into state after every call.
        - Stores the response in cache on a miss.

        ``bypass_cache_read=True`` skips the lookup but still stores the fresh
        response. A quality-gate retry sets it: the cached entry for its prompt
        is the answer that just failed.
        """
        # Popped here so it never reaches router.call as a provider kwarg.
        # A no_cache run (state._no_cache, set from the request) never replays.
        bypass_cache_read = bool(kwargs.pop("bypass_cache_read", False)) or bool(
            getattr(state, "_no_cache", False)
        )
        # The prompt to store the answer under, when it differs from the one
        # sent: a quality retry stores under the plain prompt, replacing the
        # answer that failed the gate.
        cache_as_prompt = kwargs.pop("cache_as_prompt", None)
        attempt = kwargs.pop("_retry_attempt", 0)

        # ── Temperature resolution (with retry-aware strategy) ──────────
        if "temperature" not in kwargs:
            lookup = phase_key or role
            cfg = None
            if lookup in self.phase_configs:
                cfg = self.phase_configs[lookup]
            else:
                for c in self.phase_configs.values():
                    if c.role == role:
                        cfg = c
                        break

            if cfg is None and lookup in PHASE_TEMPERATURES:
                # No declared PhaseConfig for this phase_key/role (e.g. research,
                # deep_read) — fall back to the flat temperature registry so the
                # tuned value is still used instead of silently omitting the
                # kwarg and falling through to the provider's own default.
                kwargs["temperature"] = PHASE_TEMPERATURES[lookup]
            elif cfg:
                base_temp = cfg.temperature
                strategy = getattr(cfg, "temperature_strategy", None)

                if strategy and strategy.value != "fixed":
                    from reasoner.core.protocol import TemperatureStrategy
                    if strategy == TemperatureStrategy.ESCALATE:
                        kwargs["temperature"] = min(base_temp + 0.1 * attempt, 1.0)
                    elif strategy == TemperatureStrategy.DEESCALATE:
                        kwargs["temperature"] = max(base_temp - 0.05 * attempt, 0.0)
                    elif strategy == TemperatureStrategy.SWEEP:
                        sweep_values = [0.1, 0.5, 0.9]
                        kwargs["temperature"] = sweep_values[min(attempt, len(sweep_values) - 1)]
                    else:
                        kwargs["temperature"] = base_temp
                else:
                    kwargs["temperature"] = base_temp

                # ── Reasoning effort injection ─────────────────────────────
                # Per-phase reasoning effort overrides the registry default for
                # reasoning-capable models. Merged under "reasoning" so a
                # caller-supplied extra_body is preserved. Non-reasoning models
                # ignore this; OpenRouter normalizes it across providers.
                effort = getattr(cfg, "reasoning_effort", None)
                if effort:
                    existing = kwargs.get("extra_body") or {}
                    if "reasoning" not in existing:
                        kwargs["extra_body"] = {**existing, "reasoning": {"effort": effort}}

        # ── Cache lookup ──────────────────────────────────────────────────
        # Cache key body for this call. Computed unconditionally so the cascading
        # store path below can reference it even when the lookup was skipped.
        #
        # The full prompt, for every role. Keying on its first TRUNCATION.PROBLEM
        # chars made two prompts that differ only after char 500 (candidates,
        # sources, the perspective name) share an answer, the same bug the
        # coding roles had been exempted from one by one. The key also carries
        # the tenant, so one user's cached critique is never served to another
        # (docs/plans/audit-remediation-2026-10-20.md DAT-3).
        cache_prompt = cache_as_prompt or user_prompt
        cache_tenant = getattr(state, "billing_subject", "") or state.conversation_id or ""

        # The cache key must include the system prompt. Without it, two calls
        # sharing (problem, role, model, user_prompt) collide even when their
        # system prompts differ — which silently defeated the WP1 hardening A/B
        # (the second variant replayed the first's answers verbatim) and would
        # let two presets share responses despite different phase instructions.
        #
        # Folding the digest into `phase` rather than adding a parameter closes
        # BOTH lookup paths at once: the exact key hashes `phase`, and the
        # semantic-similarity scan filters candidates on `entry.phase != phase`.
        # Prometheus labels use `role`, not this, so metrics are unaffected.
        cache_phase = f"{role}#{hashlib.sha256(system_prompt.encode()).hexdigest()[:12]}"

        if self._token_cache and self._caching_enabled and not bypass_cache_read:
            # For caching, we need a specific model_id. If cascading, we'll cache against the first model.
            # This is a simplification; a more robust cache would handle model cascades explicitly.
            model_id_for_cache = self.cascading_routing.get(role, [self.router.get(role).model])[0]
            cached_response = await self._token_cache.get(
                problem=state.problem,
                phase=cache_phase,
                model_id=model_id_for_cache,
                prompt=cache_prompt,
                agent_id=cache_tenant,
            )
            if cached_response:
                logger.info(f"[CACHE] HIT for {role} (saved ~{len(cached_response)//4} tokens)")
                # A replayed reply the phase then raises on is as bad as a fresh one.
                self._record_cache_undo(
                    {"problem": state.problem, "phase": cache_phase, "model_id": model_id_for_cache,
                     "prompt": cache_prompt, "agent_id": cache_tenant},
                    cached_response,
                )
                estimated_input = len(user_prompt) // 4
                estimated_output = len(cached_response) // 4
                # A fallback's answer is stored under the primary's id, so that the
                # lookup finds it; report the model that wrote it.
                answered_by = getattr(cached_response, "answered_by", "") or model_id_for_cache
                await self._accumulate_tokens(state, role, estimated_input, estimated_output, answered_by)
                token_meta = {
                    "input": estimated_input,
                    "output": estimated_output,
                    "total": estimated_input + estimated_output,
                }
                # Emit Prometheus cache metrics
                try:
                    from reasoner.metrics import CACHE_HITS, TOKEN_SAVINGS_USD
                    CACHE_HITS.labels(phase=role, model=model_id_for_cache).inc()
                    TOKEN_SAVINGS_USD.inc(estimated_output * 0.000001)
                except Exception:
                    pass  # Metrics are best-effort

                # Emit LLMGenerationCompleted event for cache hit
                bus = self._event_publisher or _get_event_bus()
                event = make_event(
                    PipelineEventType.LLM_GENERATION_COMPLETED,
                    aggregate_id=event_aggregate_id(state),
                    version=1,
                    model_name=answered_by,
                    system_prompt=system_prompt,
                    user_prompt=user_prompt,
                    raw_response=cached_response,
                    prompt_tokens=estimated_input,
                    completion_tokens=estimated_output,
                    total_tokens=estimated_input + estimated_output,
                    cost=0.0, # Cache hit has no cost
                    duration_seconds=0.0, # Instantaneous for cache
                    pipeline_id=event_aggregate_id(state),
                    phase_name=phase_key or role,
                    metadata={"cached": True}
                )
                await bus.publish(event)

                return cached_response, {**token_meta, "cost_usd": 0.0, "model": answered_by, "cached": True}
            else:
                # Emit cache miss metric
                try:
                    from reasoner.metrics import CACHE_MISSES
                    CACHE_MISSES.labels(phase=role, model=model_id_for_cache).inc()
                except Exception:
                    pass

        # ── Prompt compression (code blocks) ──────────────────────────────
        if self.prompt_compression:
            user_prompt = self._compress_prompt_code_blocks(user_prompt, role)

        # ── LLM call (with cascading logic if configured) ──────────────────────
        # Defensive: ensure max_tokens is always set before reaching the provider.
        # get_token_budget() and this call must agree on the unlisted-role
        # fallback (PHASE_TOKEN_BUDGETS["default"] = 1536) — this used to fall
        # back to DEFAULT_MAX_TOKENS (2048) instead, so the same unlisted role
        # got two different answers depending which of these two call sites
        # asked. 1536 is also the more conspicuous of the two: an unlisted role
        # should clip visibly, not almost-silently.
        if "max_tokens" not in kwargs:
            kwargs["max_tokens"] = get_token_budget(role)
            logger.debug(f"[EXECUTOR] defaulted max_tokens={kwargs['max_tokens']} for role={role}")

        cascading_models = self.cascading_routing.get(role)

        llm_call_start_time = time.monotonic() # Capture start time for LLM call

        if cascading_models:
            last_error: Exception | None = None
            for model_id in cascading_models:
                try:
                    logger.info(f"[CASCADING] Trying model '{model_id}' for role '{role}'...")
                    from reasoner.infrastructure.llm.registry import build_provider
                    temp_router = ProviderRouter(
                        primary=build_provider(model_id), verbose=False, direct_fallback=False,
                        telemetry=getattr(self.router, "telemetry", None),
                        run_id=getattr(self.router, "run_id", ""),
                        preset_id=getattr(self.router, "preset_id", ""),
                        method=getattr(self.router, "method", ""),
                    )

                    try:
                        raw, metadata = await temp_router.call(
                            role=role,
                            system_prompt=system_prompt,
                            user_prompt=user_prompt,
                            **kwargs,
                        )
                    except asyncio.CancelledError:
                        await self._book_cancelled_call(
                            state, role, model_id, system_prompt, user_prompt,
                        )
                        raise
                    if isinstance(raw, str) and metadata.get("finish_reason") == "length":
                        raw, metadata = await self._retry_after_truncation(
                            role, system_prompt, user_prompt, kwargs, raw, metadata,
                            router=temp_router, state=state,
                        )
                    # Billed and counted whether or not the checks below reject it.
                    await self._account_call_cost(state, role, metadata)
                    await self._accumulate_tokens(
                        state, role, metadata.get("input_tokens", 0),
                        metadata.get("output_tokens", 0), model_id,
                    )
                    llm_call_end_time = time.monotonic() # Capture end time for LLM call
                    duration_seconds = llm_call_end_time - llm_call_start_time

                    from reasoner.infrastructure.llm.ports import DegradedLLMResponse
                    if isinstance(raw, DegradedLLMResponse):
                        await self._account_call_cost(state, role, raw.metadata or {})
                        _raise_provider_cause(raw)
                        raise RuntimeError(f"Degraded response from {model_id}: {raw.error}")

                    if not raw or not raw.strip():
                        raise RuntimeError(f"Empty response from {model_id} for role={role}")

                    if role in ("fusion", "classification", "decomposition", "scoring", "meta_evaluator"):
                        # extract_json_any, not json.loads: a fenced ```json reply
                        # is good output, and this model has already been paid for.
                        from reasoner.core.parsing import extract_json_any

                        if extract_json_any(raw) is None:
                            raise RuntimeError(f"Malformed JSON from {model_id} for role={role}")

                    # ── Quality gate (fail-fast heuristics) ─────────────────────
                    if self.cascading_quality_check:
                        from reasoner.quality.quick_check import QuickQualityCheck
                        ok, reason = QuickQualityCheck.check_all(role, raw)
                        if not ok:
                            logger.warning(
                                f"[CASCADING] Model '{model_id}' response failed quick quality check: {reason}"
                            )
                            raise RuntimeError(f"Quality check failed: {reason}")

                    logger.info(f"[CASCADING] Model '{model_id}' succeeded for role '{role}'.")
                    # Stored under the first model, the one the lookup above
                    # uses; a truncated answer is not stored (DAT-3).
                    if (self._token_cache and self._caching_enabled
                            and metadata.get("finish_reason") != "length"):
                        await self._cache_store(
                            problem=state.problem,
                            phase=cache_phase,
                            model_id=cascading_models[0],
                            prompt=cache_prompt,
                            response=raw,
                            tokens_used=metadata.get("input_tokens", 0) + metadata.get("output_tokens", 0),
                            agent_id=cache_tenant,
                            answered_by=model_id,
                        )

                    # Emit LLMGenerationCompleted event for successful cascading call
                    bus = self._event_publisher or _get_event_bus()
                    event = make_event(
                        PipelineEventType.LLM_GENERATION_COMPLETED,
                        aggregate_id=event_aggregate_id(state),
                        version=1,
                        model_name=model_id,
                        system_prompt=system_prompt,
                        user_prompt=user_prompt,
                        raw_response=raw,
                        prompt_tokens=metadata.get("input_tokens", 0),
                        completion_tokens=metadata.get("output_tokens", 0),
                        total_tokens=metadata.get("input_tokens", 0) + metadata.get("output_tokens", 0),
                        cost=metadata.get("cost_usd", 0.0),
                        duration_seconds=duration_seconds,
                        pipeline_id=event_aggregate_id(state),
                        phase_name=phase_key or role,
                        metadata={"cached": False, "cascading": True}
                    )
                    await bus.publish(event)

                    return raw, metadata

                except Exception as exc:
                    last_error = exc
                    logger.warning(f"[CASCADING] Model '{model_id}' failed for role '{role}': {exc}")
                    # The next model cannot help: a 402 or 401 fails it the same way,
                    # and a tripped spend cap means it must not be billed at all.
                    # Stopping here also keeps the 402 as the error the runner sees,
                    # not a later model's RuntimeError.
                    if is_run_fatal(exc) or getattr(state, "_spend_cap_exceeded", False):
                        break

            if last_error:
                logger.error(f"All cascading models failed for role={role}: {last_error}")
                # Emit LLMGenerationCompleted event for failed cascading
                bus = self._event_publisher or _get_event_bus()
                event = make_event(
                    PipelineEventType.LLM_GENERATION_COMPLETED,
                    aggregate_id=event_aggregate_id(state),
                    version=1,
                    model_name="unknown", # Model failed, so unknown
                    system_prompt=system_prompt,
                    user_prompt=user_prompt,
                    raw_response="",
                    prompt_tokens=0,
                    completion_tokens=0,
                    total_tokens=0,
                    cost=0.0,
                    duration_seconds=time.monotonic() - llm_call_start_time,
                    pipeline_id=event_aggregate_id(state),
                    phase_name=phase_key or role,
                    metadata={"cached": False, "cascading": True, "failed": True, "error": str(last_error)}
                )
                await bus.publish(event)

                if isinstance(last_error, ProviderError):
                    raise last_error  # keeps a 402/429 visible to the runner
                raise RuntimeError(f"All cascading models failed for role={role}: {last_error}") from last_error
            else:
                logger.error(f"Unknown error in cascading for role={role}")
                # Emit LLMGenerationCompleted event for unknown cascading error
                bus = self._event_publisher or _get_event_bus()
                event = make_event(
                    PipelineEventType.LLM_GENERATION_COMPLETED,
                    aggregate_id=event_aggregate_id(state),
                    version=1,
                    model_name="unknown",
                    system_prompt=system_prompt,
                    user_prompt=user_prompt,
                    raw_response="",
                    prompt_tokens=0,
                    completion_tokens=0,
                    total_tokens=0,
                    cost=0.0,
                    duration_seconds=time.monotonic() - llm_call_start_time,
                    pipeline_id=event_aggregate_id(state),
                    phase_name=phase_key or role,
                    metadata={"cached": False, "cascading": True, "failed": True, "error": f"Unknown error in cascading for role={role}"}
                )
                await bus.publish(event)

                raise RuntimeError(f"Unknown error in cascading for role={role}")

        else: # No cascading routing, use standard routing
            logger.info(f"[CACHE] MISS for {role}")
            # Publish the conversation-history block as the user prompt's stable
            # head. Prompt builders place it ahead of the per-turn question, so
            # providers that honour explicit breakpoints can cache it across
            # turns of the same conversation.
            with user_cache_prefix(getattr(state, "_followup_cache", "") or ""):
                try:
                    raw, metadata = await self.router.call(
                        role=role,
                        system_prompt=system_prompt,
                        user_prompt=user_prompt,
                        **kwargs,
                    )
                except asyncio.CancelledError:
                    await self._book_cancelled_call(
                        state, role, getattr(self.router.resolve(role), "model", "unknown"),
                        system_prompt, user_prompt,
                    )
                    raise
            llm_call_end_time = time.monotonic() # Capture end time for LLM call
            duration_seconds = llm_call_end_time - llm_call_start_time

            from reasoner.infrastructure.llm.ports import DegradedLLMResponse
            if isinstance(raw, DegradedLLMResponse):
                logger.error(f"LLM degraded for role={role}: {raw.error}")
                # Emit LLMGenerationCompleted event for degraded response
                bus = self._event_publisher or _get_event_bus()
                event = make_event(
                    PipelineEventType.LLM_GENERATION_COMPLETED,
                    aggregate_id=event_aggregate_id(state),
                    version=1,
                    model_name=metadata.get("model", "unknown"),
                    system_prompt=system_prompt,
                    user_prompt=user_prompt,
                    raw_response=raw.error, # Store error message
                    prompt_tokens=metadata.get("input_tokens", 0),
                    completion_tokens=metadata.get("output_tokens", 0),
                    total_tokens=metadata.get("input_tokens", 0) + metadata.get("output_tokens", 0),
                    cost=metadata.get("cost_usd", 0.0),
                    duration_seconds=duration_seconds,
                    pipeline_id=event_aggregate_id(state),
                    phase_name=phase_key or role,
                    metadata={"cached": False, "degraded": True, "error": raw.error}
                )
                await bus.publish(event)

                # Discarded attempts were billed even though the call failed.
                await self._account_call_cost(state, role, raw.metadata or {})
                _raise_provider_cause(raw)
                raise RuntimeError(raw.error)

            if not raw or not raw.strip():
                logger.warning(f"LLM returned empty response for role={role}; possible content filter or API error")
                # Emit LLMGenerationCompleted event for empty response
                bus = self._event_publisher or _get_event_bus()
                event = make_event(
                    PipelineEventType.LLM_GENERATION_COMPLETED,
                    aggregate_id=event_aggregate_id(state),
                    version=1,
                    model_name=metadata.get("model", "unknown"),
                    system_prompt=system_prompt,
                    user_prompt=user_prompt,
                    raw_response=raw,
                    prompt_tokens=metadata.get("input_tokens", 0),
                    completion_tokens=metadata.get("output_tokens", 0),
                    total_tokens=metadata.get("input_tokens", 0) + metadata.get("output_tokens", 0),
                    cost=metadata.get("cost_usd", 0.0),
                    duration_seconds=duration_seconds,
                    pipeline_id=event_aggregate_id(state),
                    phase_name=phase_key or role,
                    metadata={"cached": False, "empty_response": True}
                )
                await bus.publish(event)

            if isinstance(raw, str) and metadata.get("finish_reason") == "length":
                raw, metadata = await self._retry_after_truncation(
                    role, system_prompt, user_prompt, kwargs, raw, metadata, state=state,
                )

            cost_usd = await self._account_call_cost(state, role, metadata)
            input_tokens = metadata.get("input_tokens", 0)
            output_tokens = metadata.get("output_tokens", 0)
            model = metadata.get("model", "unknown")
            await self._accumulate_tokens(state, role, input_tokens, output_tokens, model)

            # A truncated answer is not cached: it would replay the failure for
            # every run of this problem within the TTL (DAT-3).
            truncated = metadata.get("finish_reason") == "length"
            if (self._token_cache and self._caching_enabled and raw and raw.strip()
                    and not truncated):
                model_id = self.router.get(role).model if hasattr(self.router, "get") else "unknown"
                await self._cache_store(
                    problem=state.problem,
                    phase=cache_phase,
                    model_id=model_id,
                    prompt=cache_prompt,
                    response=raw,
                    tokens_used=input_tokens + output_tokens,
                    agent_id=cache_tenant,
                    answered_by="" if model == "unknown" else model,
                )

            # Emit LLMGenerationCompleted event for successful standard call
            bus = self._event_publisher or _get_event_bus()
            event = make_event(
                PipelineEventType.LLM_GENERATION_COMPLETED,
                aggregate_id=event_aggregate_id(state),
                version=1,
                model_name=model,
                system_prompt=system_prompt,
                user_prompt=user_prompt,
                raw_response=raw,
                prompt_tokens=input_tokens,
                completion_tokens=output_tokens,
                total_tokens=input_tokens + output_tokens,
                cost=cost_usd,
                duration_seconds=duration_seconds,
                pipeline_id=event_aggregate_id(state),
                phase_name=phase_key or role,
                metadata={"cached": False, "cascading": False}
            )
            await bus.publish(event)

            return raw, metadata

    async def _retry_after_truncation(
        self,
        role: str,
        system_prompt: str,
        user_prompt: str,
        kwargs: dict[str, Any],
        raw: str,
        metadata: dict[str, Any],
        router: Any = None,
        state: PipelineState | None = None,
    ) -> tuple[str, dict[str, Any]]:
        """One-shot retry at a doubled budget when finish_reason="length".

        A response cut off mid-generation is byte-identical to a complete one
        everywhere above the provider — this is the only place that ever sees
        finish_reason, so it is the only place that can react to it. For a
        role whose contract is JSON (checked via the same heuristic that gates
        response_format in infrastructure.llm.utils), a truncated response is
        cut mid-object and extract_json() cannot recover from that no matter
        how the prompt is worded — doubling the budget once is cheaper than
        the phase, and everything downstream of it, failing outright. Prose
        roles are left alone: long output is not necessarily broken output.

        Never raises: a retry that also degrades or comes back empty just
        means the original (truncated) answer is still the best one available,
        so it is returned unchanged rather than losing it to a second failure.
        """
        model = metadata.get("model", "unknown")
        current_budget = kwargs.get("max_tokens") or get_token_budget(role)
        logger.warning(
            "[EXECUTOR] role=%s model=%s truncated at max_tokens=%s (finish_reason=length)",
            role, model, current_budget,
        )
        _record_truncation(role, model)
        metadata["truncated"] = True

        if not _requests_strict_json(system_prompt, user_prompt):
            return raw, metadata

        retry_budget = min(current_budget * 2, TRUNCATION_RETRY_MAX_TOKENS)
        # The provider adds room for thinking up to this same ceiling, so a first
        # reply that already reached it would only be repeated, and billed again.
        if (
            retry_budget <= current_budget
            or (metadata.get("output_tokens") or 0) >= TRUNCATION_RETRY_MAX_TOKENS
        ):
            return raw, metadata

        logger.warning(
            "[EXECUTOR] retrying role=%s at max_tokens=%d after truncation", role, retry_budget,
        )
        from reasoner.infrastructure.llm.ports import DegradedLLMResponse
        retry_kwargs = {**kwargs, "max_tokens": retry_budget}
        try:
            retried_raw, retried_metadata = await (router or self.router).call(
                role=role, system_prompt=system_prompt, user_prompt=user_prompt,
                **retry_kwargs,
            )
        except asyncio.CancelledError:
            # The first call is already paid for and its cost is known; the
            # caller books it only after this returns, which it now never does.
            if state is not None:
                await self._book_cancelled_call(
                    state, role, model, system_prompt, user_prompt, spent=metadata,
                )
            raise
        if not isinstance(retried_raw, str) or not retried_raw.strip():
            # Retry degraded (timeout, provider error) or came back empty —
            # the truncated original is still the best answer available. An
            # empty-but-billed retry still cost money: add it to the original.
            others = [retried_metadata] if isinstance(retried_metadata, dict) else []
            if isinstance(retried_raw, DegradedLLMResponse):
                others.append(retried_raw.metadata or {})
            _fold_spend(metadata, *others)
            return raw, metadata

        # Fold the wasted first attempt's spend into the total so cost/spend-cap
        # accounting (below, in the caller) reflects what was actually charged,
        # not just the retry's numbers.
        _fold_spend(retried_metadata, metadata)
        retried_metadata["truncated_retry"] = True
        retried_metadata["truncated"] = retried_metadata.get("finish_reason") == "length"
        if retried_metadata["truncated"]:
            _record_truncation(role, retried_metadata.get("model", model))
        return retried_raw, retried_metadata

    async def _cache_store(self, **entry: Any) -> None:
        """Store a reply; a phase attempt that then raises deletes it (core.cache_scope)."""
        cache = self._token_cache
        if cache is None:
            return
        await cache.set(**entry)
        key = {k: entry[k] for k in ("problem", "phase", "model_id", "prompt", "agent_id")}
        self._record_cache_undo(key, entry["response"])

    def _record_cache_undo(self, key: dict[str, Any], response: str) -> None:
        """Let a failing phase attempt delete this entry, if it still holds ``response``."""
        cache = self._token_cache
        if cache is not None and hasattr(cache, "delete"):
            cache_scope.record(lambda: cache.delete(**key, response=response))

    async def _book_cancelled_call(
        self, state: PipelineState, role: str, model: str, system_prompt: str, user_prompt: str,
        spent: dict[str, Any] | None = None,
    ) -> None:
        """Book the prompt side of a call that Timeout/Stop cancelled.

        The provider may already bill it, so spend caps and credit true-up must
        see it. Output is unknown, so it is not estimated. *spent* is an earlier
        call in the same request that completed before the cancel.
        """
        try:
            if spent:
                await self._account_call_cost(state, role, spent)
            await self._account_call_cost(state, role, {
                "model": model,
                "input_tokens": (len(system_prompt) + len(user_prompt)) // 4,
            })
        except Exception as exc:  # the cancellation must still propagate
            logger.warning("Cancelled-call cost not booked for %s: %s", role, exc)

    async def _account_call_cost(
        self, state: PipelineState, role: str, metadata: dict[str, Any]
    ) -> float:
        """Put one billed call's cost on the run. This is the only place cost enters state.

        It is called from the normal path and from every cascade attempt,
        accepted or rejected. Cascade calls used to add tokens and no cost, so
        the coding presets that cascade reported less than they spent and
        slipped past the spend caps
        (docs/plans/audit-remediation-2026-10-20.md BIL-2).
        """
        cost_usd = metadata.get("cost_usd", 0.0) or 0.0
        model = metadata.get("model", "unknown")

        # P1.9: If the provider didn't return a real cost, estimate from token counts.
        # pricing_resolver, not domain.pricing: it resolves registry aliases and
        # direct-provider ids that domain.pricing prices at the $1/$5 default.
        # Always asked, not only when nothing was reported: call_cost_usd adds the cost
        # of the replies the router discarded, which cost_usd no longer carries.
        if cost_usd <= 0 or metadata.get("discarded_cost_usd"):
            try:
                from reasoner.infrastructure.llm.pricing_resolver import call_cost_usd
                cost_usd = call_cost_usd(metadata)
            except Exception as exc:
                # Leaving cost at 0 is not neutral: total_cost_usd stops
                # growing, so the spend ceilings below never fire, and the
                # run reports $0.00 -- which is exactly what a cache hit
                # looks like.
                degraded(
                    "executor.cost_estimate",
                    None,
                    exc=exc,
                    state=state,
                    detail=f"model={model}",
                )

        if cost_usd > 0:
            state.total_cost_usd += cost_usd
            # Accumulate: a role called twice (retry) showed only its last call.
            state.phase_costs[role] = state.phase_costs.get(role, 0.0) + cost_usd
            # Populate phase_costs_by_key (defined but never written)
            tracking_key = getattr(state, "_current_phase_key", None)
            if tracking_key:
                prev = state.cost_state.phase_costs_by_key.get(tracking_key, 0.0)
                state.cost_state.phase_costs_by_key[tracking_key] = prev + cost_usd

        # Update Prometheus run-cost gauge
        try:
            from reasoner.infrastructure.metrics import REASONER_RUN_COST_USD
            REASONER_RUN_COST_USD.set(state.total_cost_usd)
        except Exception:
            pass

        # P1.9: Spend ceilings — stop further LLM calls once one is crossed
        if cost_usd > 0:
            await self._enforce_spend_caps(state, cost_usd)
        return cost_usd

    async def _enforce_spend_caps(self, state: PipelineState, cost_usd: float) -> None:
        """Halt the run if this call pushed it past a spend ceiling.

        Ceilings come from the caller's subscription tier, stamped onto state
        during preflight. When state carries none — CLI runs, tests, any path
        that never resolved a user — the deployment-wide SPEND_CAP_* settings
        apply instead, preserving the pre-tier behaviour.

        Sets `_spend_cap_exceeded`, which the phase runners check to skip every
        remaining phase. Never raises: a failure to enforce must not take down
        a run that is otherwise fine.
        """
        try:
            from reasoner.core.settings import settings

            per_run = getattr(state, "spend_cap_per_run_usd", 0.0) or settings.SPEND_CAP_PER_RUN_USD
            monthly = getattr(state, "spend_cap_monthly_usd", 0.0) or settings.SPEND_CAP_MONTHLY_USD

            # Fall back to the conversation when no billing subject was
            # resolved, so unauthenticated runs stay bounded per conversation
            # rather than becoming unbounded.
            subject = getattr(state, "billing_subject", "") or state.conversation_id or "anonymous"

            # Monthly needs a real billing subject. Keyed on a conversation id it
            # capped nothing (each conversation starts at zero) and left one
            # ledger entry, plus a 40-day Valkey key, per anonymous conversation.
            # Every call is booked, before any cap check: booking only until the
            # first halt left the crossing call, and every call still in flight
            # after it, off the ledger, so the monthly cap under-counted.
            monthly_total: float | None = None
            if monthly > 0 and getattr(state, "billing_subject", ""):
                from reasoner.infrastructure.llm import spend_tracker

                monthly_total = await spend_tracker.record_shared(subject, cost_usd)

            if getattr(state, "_spend_cap_exceeded", False):
                return

            if per_run > 0 and state.total_cost_usd > per_run:
                await self._halt_on_cap(state, "per_run", per_run, state.total_cost_usd, subject)
                return

            if monthly_total is not None and monthly_total > monthly:
                await self._halt_on_cap(state, "monthly", monthly, monthly_total, subject)
        except Exception:
            logger.debug("Spend cap enforcement failed", exc_info=True)

    async def _halt_on_cap(
        self,
        state: PipelineState,
        cap_type: str,
        cap_amount: float,
        total_cost: float,
        subject: str,
    ) -> None:
        """Mark the run halted, emit the domain event, and bump the metric."""
        state._spend_cap_exceeded = True
        try:
            state.spend_cap_hit = cap_type
        except Exception as exc:
            # The run still halts -- _spend_cap_exceeded is already set above --
            # but nothing downstream can say which ceiling stopped it.
            degraded("executor.spend_cap_record", None, exc=exc, state=state)

        logger.warning(
            "%s spend cap of $%.2f exceeded for %s (tier=%s, spent $%.2f). Halting further LLM calls.",
            cap_type,
            cap_amount,
            subject,
            getattr(state, "subscription_tier", "") or "unknown",
            total_cost,
        )

        try:
            from reasoner.application.event_bus.bus import get_event_bus
            from reasoner.core.events.domain_events import SaaSEventType

            evt = make_event(
                SaaSEventType.SPEND_CAP_EXCEEDED,
                # The run id, never the billing subject: a user id as aggregate id
                # left the event under a key no erase of the run's owner reaches.
                aggregate_id=event_aggregate_id(state),
                version=1,
                metadata={
                    "cap_type": cap_type,
                    "cap_amount": cap_amount,
                    "total_cost": total_cost,
                    "tier": getattr(state, "subscription_tier", "") or "unknown",
                },
            )
            await get_event_bus().publish(evt)
        except Exception as exc:
            # This event is how billing and observability learn a caller was
            # cut off mid-run. Dropped silently, the halt exists only in this
            # process's own logs.
            degraded("executor.spend_cap_event", None, exc=exc, state=state)

        try:
            from reasoner.infrastructure.metrics import REASONER_SPEND_CAP_EXCEEDED_TOTAL

            REASONER_SPEND_CAP_EXCEEDED_TOTAL.labels(cap_type=cap_type).inc()
        except Exception:
            pass

    async def _accumulate_tokens(
        self,
        state: PipelineState,
        role: str,
        input_tokens: int,
        output_tokens: int,
        model: str,
    ) -> None:
        """Update all token and model tracking fields on state. Thread-safe (C1)."""
        async with self._token_lock:
            state.phase_models[role] = model

            prior = state.detailed_token_usage.get(role, {"input": 0, "output": 0, "total": 0})
            state.detailed_token_usage[role] = {
                "input": prior["input"] + input_tokens,
                "output": prior["output"] + output_tokens,
                "total": prior["total"] + input_tokens + output_tokens,
            }

            tracking_key = getattr(state, "_current_phase_key", None)
            if tracking_key:
                if tracking_key not in state.phase_tokens:
                    state.phase_tokens[tracking_key] = {"input": 0, "output": 0}
                state.phase_tokens[tracking_key]["input"] += input_tokens
                state.phase_tokens[tracking_key]["output"] += output_tokens

                if tracking_key not in state.cost_state._phase_models_by_key:
                    state.cost_state._phase_models_by_key[tracking_key] = []
                # Normalize model names: use the last segment after '/' as canonical
                # form (e.g. both 'qwen3.5-flash-02-23' and 'qwen/qwen3.5-flash-02-23'
                # represent the same model). Prevents display concatenation (P4).
                model_canonical = model.split("/")[-1]
                existing = state.cost_state._phase_models_by_key[tracking_key]
                if not any(model_canonical == e.split("/")[-1] for e in existing):
                    existing.append(model)

    # Map common markdown language tags to file extensions
    _LANG_TO_EXT: ClassVar[dict[str, str]] = {
        "python": "py",
        "javascript": "js",
        "typescript": "ts",
        "rust": "rs",
        "go": "go",
        "shell": "sh",
        "bash": "sh",
        "java": "java",
        "c": "c",
        "cpp": "cpp",
        "csharp": "cs",
        "ruby": "rb",
        "php": "php",
        "swift": "swift",
        "kotlin": "kt",
        "scala": "scala",
        "r": "r",
        "sql": "sql",
        "html": "html",
        "css": "css",
        "json": "json",
        "yaml": "yaml",
        "xml": "xml",
    }

    @classmethod
    def _compress_prompt_code_blocks(cls, prompt: str, role: str) -> str:
        """Compress fenced code blocks inside a prompt to save tokens.

        Only compresses for roles that typically carry large code context.
        Uses the existing ContextCompressor from reasoner.neuro.compression.
        """
        # Skip compression for roles that don't typically have code
        # Not "primary", "context_vetting" or "deep_read": they carry the
        # user's own text, where a "#" line in a fence is content, not a
        # comment to strip (docs/plans/audit-remediation-2-2026-10-20.md DAT-9).
        code_heavy_roles = {
            "coding_spec", "coding_generate", "coding_review",
            "coding_tests", "coding_assemble",
        }
        if role not in code_heavy_roles:
            return prompt

        from reasoner.neuro.compression import smart_compress

        def _replace_block(match: re.Match) -> str:
            lang = match.group(1) or ""
            code = match.group(2)
            # Normalize markdown language tag to file extension
            ext = cls._LANG_TO_EXT.get(lang.lower(), lang)
            # Use minimal compression (remove comments/blank lines)
            compressed = smart_compress(code, ext=ext, level="minimal")
            return f"```{lang}\n{compressed}\n```"

        return _CODE_FENCE_RE.sub(_replace_block, prompt)
