"""Direct answer streaming execution.

Imperative shell for the HyperGate DIRECT / WEB_SEARCH routes: turns a
prompt (built by ``reasoner.phases.direct``, pure) into an SSE stream by
calling the LLM through ``ProviderRouter`` — never a bare provider — so this
path gets the same circuit breaker, cost accounting, and prompt caching as
every other LLM call in the pipeline.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from collections.abc import AsyncGenerator
from typing import Any

from reasoner.api.sse_utils import _event
from reasoner.core.logging_utils import redact_capped
from reasoner.infrastructure.llm.pricing_resolver import call_cost_usd
from reasoner.infrastructure.llm.router import ProviderRouter
from reasoner.phases.direct import (
    DIRECT_WEB_SEARCH_SYSTEM,
    DirectProfile,
    build_direct_prompt,
    select_direct_profile,
)

logger = logging.getLogger(__name__)

CANCELLED = object()


async def race_cancel(awaitable: Any, cancel_event: asyncio.Event | None) -> Any:
    """Result of ``awaitable``, or CANCELLED when ``cancel_event`` fires first.

    The losing work is cancelled.
    """
    if cancel_event is None:
        return await awaitable
    task = asyncio.ensure_future(awaitable)
    waiter = asyncio.ensure_future(cancel_event.wait())
    try:
        await asyncio.wait({task, waiter}, return_when=asyncio.FIRST_COMPLETED)
        return task.result() if task.done() else CANCELLED
    finally:
        for t in (task, waiter):
            t.cancel()
        await asyncio.gather(task, waiter, return_exceptions=True)


def _with_extra_cost(meta: dict[str, Any], extra_usd: float) -> dict[str, Any]:
    if extra_usd <= 0:
        return meta
    # call_cost_usd has folded the discarded_* spend into the total; drop the keys so
    # the next call_cost_usd on this metadata does not add it a second time.
    kept = {k: v for k, v in meta.items() if not k.startswith("discarded_")}
    return {**kept, "cost_usd": call_cost_usd(meta) + extra_usd}


async def _call_with_model_fallback(
    router: ProviderRouter,
    models: tuple[str, ...],
    system_prompt: str,
    user_prompt: str,
    max_tokens: int,
    temperature: float,
) -> tuple[str, dict[str, Any]]:
    """Try each preferred model in order, falling back to ``router``'s own routing.

    Every attempt goes through a ``ProviderRouter.call`` (never a bare
    provider) so circuit breaker, telemetry, and prompt-cache breakpoints
    apply uniformly regardless of which model answers.
    """
    from reasoner.infrastructure.llm.registry import build_provider

    last_error: Exception | None = None
    # Spend on attempts that produced no usable answer is still owed to the provider.
    wasted_usd = 0.0
    for model_id in models:
        try:
            # A failure moves to the next listed model, not to the direct vendor lane.
            temp_router = ProviderRouter(
                primary=build_provider(model_id), verbose=False, direct_fallback=False,
            )
            response, meta = await temp_router.call(
                role="primary",
                system_prompt=system_prompt,
                user_prompt=user_prompt,
                max_tokens=max_tokens,
                temperature=temperature,
            )
            if isinstance(response, str) and response.strip():
                return response, _with_extra_cost(meta, wasted_usd)
            wasted_usd += call_cost_usd(meta)
            last_error = RuntimeError(f"empty response from {model_id}")
        except Exception as exc:
            last_error = exc
            logger.warning("Direct answer: model %s failed, trying next: %s", model_id, exc)

    if models:
        logger.warning("Direct answer: all preferred models failed (%s), using router primary", last_error)

    response, meta = await router.call(
        role="primary",
        system_prompt=system_prompt,
        user_prompt=user_prompt,
        max_tokens=max_tokens,
        temperature=temperature,
    )
    if not isinstance(response, str):
        # DegradedLLMResponse — every provider in the chain failed.
        raise RuntimeError(getattr(response, "error", "all providers failed") or "all providers failed")
    return response, _with_extra_cost(meta, wasted_usd)


async def _stream_direct_answer(
    router: ProviderRouter,
    problem: str,
    run_id: str,
    cancel_event: asyncio.Event | None = None,
    conversation_history: list[dict[str, str]] | None = None,
    previous_synthesis: str = "",
    turn_number: int = 1,
    preset_name: str = "",
    web_search: bool = False,
) -> AsyncGenerator[str, None]:
    """Stream a direct LLM answer as a virtual single-phase pipeline for UI compatibility."""
    yield _event({"type": "start"})

    if cancel_event and cancel_event.is_set():
        yield _event({"type": "cancelled", "message": "Pipeline stopped by user"})
        return

    yield _event({"type": "phase_start", "phase": 0, "name": "Direct Response"})
    phase_start = time.monotonic()

    user_prompt = build_direct_prompt(problem, conversation_history, previous_synthesis, turn_number)

    if web_search:
        profile = DirectProfile(
            system_prompt=DIRECT_WEB_SEARCH_SYSTEM,
            max_tokens=2048,
            temperature=0.7,
            models=(),  # resolved via PERPLEXITY_SEARCH_TIER below, not the generic fallback chain
        )
    else:
        profile = select_direct_profile(problem, preset_name)

    try:
        if web_search:
            from reasoner.core.settings import settings
            from reasoner.infrastructure.llm.registry import build_provider

            # The search model alone: falling back to the run's router answered a
            # real-time question from model memory (method audit 4, D7).
            router = ProviderRouter(
                primary=build_provider(settings.PERPLEXITY_SEARCH_TIER), verbose=False
            )
            models: tuple[str, ...] = ()
        else:
            models = profile.models
        # A Stop from another worker only sets the event; without the race the
        # LLM call ran to completion and was billed.
        result = await race_cancel(
            _call_with_model_fallback(
                router, models,
                profile.system_prompt, user_prompt, profile.max_tokens, profile.temperature,
            ),
            cancel_event,
        )
        if result is CANCELLED:
            yield _event({"type": "cancelled", "message": "Pipeline stopped by user"})
            return
        response, meta = result
    except Exception as exc:
        logger.error("Direct answer failed: %s", exc)
        if web_search:
            # The search results stand in for the search model; if the search
            # fails too, it raises and the driver sends the error frame.
            from reasoner.api.execution.web_search import _stream_web_search_results

            results = _stream_web_search_results(problem, run_id, cancel_event=cancel_event)
            async for chunk in results:
                frame = json.loads(chunk[6:]) if chunk.startswith("data: ") else {}
                # Both already sent above: a second phase 0 start gave the UI two phases.
                if frame.get("type") == "start" or (
                    frame.get("type") == "phase_start" and frame.get("phase") == 0
                ):
                    continue
                yield chunk
            return
        err_msg = redact_capped(f"{type(exc).__name__}: {exc}")[:120]
        yield _event({"type": "phase_error", "phase": 0, "error": err_msg})
        yield _event({
            "type": "done",
            "errors": [err_msg],
            "total_tokens": {"input": 0, "output": 0, "total": 0},
            "duration": time.monotonic() - phase_start,
        })
        return

    duration = time.monotonic() - phase_start
    input_tokens = meta.get("input_tokens", 0)
    output_tokens = meta.get("output_tokens", 0)
    # The `done` frame is what metering bills. It carried no cost, so DIRECT
    # and WEB_SEARCH answers were charged $0 (BIL-2).
    cost_usd = call_cost_usd(meta)

    yield _event({
        "type": "phase_complete",
        "phase": 0,
        "name": "Direct Response",
        "data": {
            "solution": response,
            "tokens": {"input": input_tokens, "output": output_tokens},
            "duration": duration,
        },
    })
    yield _event({
        "type": "done",
        "errors": [],
        "total_tokens": {
            "input": input_tokens,
            "output": output_tokens,
            "total": input_tokens + output_tokens,
        },
        "total_cost_usd": cost_usd,
        "duration": duration,
    })
