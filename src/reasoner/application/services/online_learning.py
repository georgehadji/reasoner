"""ACR Phase 6 online learning, application side (plan §6.6).

Three pieces, all depending on ``core/ports/online_learning_port`` and never on
the infrastructure learner:

- ``RunCallRecorder`` buffers one run's per-call telemetry on its router.
- ``run_arm_events`` turns that buffer plus the finished ``PipelineState`` into
  one reward event per (alias, role) arm. Reward inputs are process quality
  only — completion, critique score, stress-test survival — never a user
  rating (docs/SYCOPHANCY_MITIGATION.md §3.1).
- ``suggest_generator_routing`` asks the learner to re-assign the preset's own
  generator models across its generator roles, and drops any suggestion that
  ``core/learning_guard.check_learned_assignment`` refuses.
"""

from __future__ import annotations

import asyncio
import logging
from collections import defaultdict
from collections.abc import Coroutine, Mapping
from dataclasses import replace
from typing import Any

from reasoner.core import model_policy
from reasoner.core.degrade import degraded
from reasoner.core.learning_guard import (
    GENERATOR_ROLES,
    LAB_FLOOR,
    check_learned_assignment,
)
from reasoner.core.ports.model_registry_port import (
    ModelRegistryPort,
    get_model_registry_port,
)
from reasoner.core.ports.online_learning_port import OnlineLearningPort
from reasoner.core.ports.telemetry_port import (
    CallTelemetryStorePort,
    get_call_telemetry_store,
)
from reasoner.domain.preset_core import get_preset_price_tier
from reasoner.domain.telemetry import (
    NOT_THE_MODELS_FAULT,
    LLMCallTelemetry,
    ModelRoleStats,
)

logger = logging.getLogger(__name__)


class RunCallRecorder:
    """``CallTelemetryPort`` that keeps a run's calls for the learner and the leaderboard.

    Forwards each call to ``inner`` when that is a real call-telemetry store, so
    attaching the recorder never hides calls from one. A failure that says nothing
    about the model (circuit open, no credit) is not kept: it would lower its score.
    """

    def __init__(self, inner: Any = None) -> None:
        self.calls: list[LLMCallTelemetry] = []
        self._inner = inner if hasattr(inner, "record_call") else None

    async def record_call(self, event: LLMCallTelemetry) -> None:
        if event.fallback_reason not in NOT_THE_MODELS_FAULT:
            self.calls.append(event)
        if self._inner is not None:
            await self._inner.record_call(event)

    async def query_model_role_stats(
        self, model_id: str, role: str, window_hours: int = 168,
    ) -> ModelRoleStats:
        if self._inner is not None:
            stats: ModelRoleStats = await self._inner.query_model_role_stats(
                model_id, role, window_hours,
            )
            return stats
        return ModelRoleStats(model_id=model_id, role=role)

    async def query_role_leaderboard(
        self, role: str, window_hours: int = 168, limit: int = 10,
    ) -> list[ModelRoleStats]:
        if self._inner is not None:
            board: list[ModelRoleStats] = await self._inner.query_role_leaderboard(
                role, window_hours, limit,
            )
            return board
        return []


def _name(perspective: Any) -> str:
    return str(getattr(perspective, "value", perspective) or "").lower()


def _perspective_quality(state: Any) -> dict[str, tuple[float | None, bool | None]]:
    """role -> (mean critique total 0-10, mean stress survival >= 0.5)."""
    critique: dict[str, list[float]] = defaultdict(list)
    for score in getattr(state, "scores", None) or []:
        critique[_name(score.perspective)].append(float(score.total))
    stress: dict[str, list[float]] = defaultdict(list)
    for result in getattr(state, "stress_results", None) or []:
        if result.perspective:
            stress[_name(result.perspective)].append(float(result.survival_rate))
    return {
        role: (
            min(10.0, sum(critique[role]) / len(critique[role])) if critique[role] else None,
            (sum(stress[role]) / len(stress[role]) >= 0.5) if stress[role] else None,
        )
        for role in set(critique) | set(stress)
    }


def run_arm_events(recorder: RunCallRecorder, state: Any, router: Any) -> list[LLMCallTelemetry]:
    """One reward event per (alias, role) arm the run called.

    ``model_id`` becomes the registry alias the router assigned, not the served
    model string, so arms match what ACR and the presets route. An arm whose
    every call succeeded carries its perspective's critique and stress signals;
    an arm with a failed call carries none, and is scored on completion alone.
    """
    routing = dict(getattr(router, "routing_ids", None) or {})
    fallbacks = dict(getattr(router, "fallback_routing_ids", None) or {})
    primary = getattr(router, "primary_id", "") or ""
    cascades = getattr(router, "cascading_routing_ids", None) or {}

    arms: dict[tuple[str, str], list[LLMCallTelemetry]] = defaultdict(list)
    for call in recorder.calls:
        if call.role in cascades:
            continue  # served by a cascade entry, not by the role's alias
        table = fallbacks if call.is_fallback else routing
        alias = table.get(call.role) or primary
        if alias:
            arms[(alias, call.role)].append(call)

    quality = _perspective_quality(state)
    events = []
    for (alias, role), calls in arms.items():
        ok = all(c.success for c in calls)
        critique, survived = quality.get(role, (None, None)) if ok else (None, None)
        events.append(replace(
            calls[-1], model_id=alias, success=ok, json_valid=None,
            critique_score=critique, stress_test_pass=survived,
        ))
    return events


def check_against_preset(
    learned: Mapping[str, str],
    preset_routing: Mapping[str, str],
    preset_id: str,
    registry: ModelRegistryPort | None = None,
) -> tuple[bool, str]:
    """``check_learned_assignment`` with this run's registry, blocs and tier."""
    registry = registry or get_model_registry_port()
    return check_learned_assignment(
        learned, preset_routing,
        lab_of=registry.vendor_of,
        bloc_of=registry.bloc_of,
        served_of=registry.resolved_model_of,
        allowed_blocs=model_policy.allowed_blocs() or model_policy.run_blocs(preset_id),
        min_labs=LAB_FLOOR.get(get_preset_price_tier(preset_id), LAB_FLOOR["budget"]),
    )


async def suggest_generator_routing(
    learner: OnlineLearningPort,
    routing: Mapping[str, str],
    preset_id: str,
    registry: ModelRegistryPort | None = None,
) -> dict[str, str]:
    """The learner's generator-role assignment, or {} to keep ``routing``.

    Candidates are only the models ``routing`` already gives its generator
    roles, minus any bloc the run excludes; each model is used once. The
    result is refused whole unless ``check_learned_assignment`` passes.
    """
    gens = sorted(r for r, m in routing.items() if r in GENERATOR_ROLES and m)
    if len(gens) < 2:
        return {}
    registry = registry or get_model_registry_port()
    allowed = model_policy.allowed_blocs() or model_policy.run_blocs(preset_id)
    pool = [
        m for m in dict.fromkeys(routing[r] for r in gens)
        if allowed is None or registry.bloc_of(m) in allowed
    ]

    learned: dict[str, str] = {}
    taken: set[str] = set()
    for role in gens:
        free = [m for m in pool if m not in taken]
        pick = await learner.suggest(role, free) if len(free) >= 2 else None
        if pick is None:
            # Abstained: keep the preset's model, or the next free one if a
            # swap already took it (the displaced half of a swap).
            if routing[role] not in taken or not free:
                pick = routing[role]
            else:
                pick = free[0]
        learned[role] = pick
        taken.add(pick)

    if all(learned[r] == routing[r] for r in gens):
        return {}
    ok, reason = check_against_preset({**routing, **learned}, routing, preset_id, registry)
    if not ok:
        logger.info("ACR learning suggestion for %s refused: %s", preset_id, reason)
        return {}
    return learned


# Strong references: the loop only keeps weak ones to tasks.
_BACKGROUND: set[asyncio.Task[None]] = set()


async def _learn(
    learner: OnlineLearningPort,
    events: list[LLMCallTelemetry],
    routing: dict[str, str],
    preset_id: str,
    mode: str,
) -> None:
    try:
        await learner.observe(events)
        if mode == "shadow":
            suggestion = await suggest_generator_routing(learner, routing, preset_id)
            if suggestion:
                logger.info(
                    "ACR learning (shadow) would route %s generators as %s", preset_id, suggestion,
                )
    except Exception as exc:
        degraded("acr_learning.observe", None, exc=exc)


def _in_background(work: Coroutine[Any, Any, None]) -> asyncio.Task[None]:
    task = asyncio.ensure_future(work)
    _BACKGROUND.add(task)
    task.add_done_callback(_BACKGROUND.discard)
    return task


def leaderboard_rows(
    recorder: RunCallRecorder, state: Any, router: Any, registry: ModelRegistryPort | None = None,
) -> list[LLMCallTelemetry]:
    """The run's calls as the admin leaderboard groups them: every call, by alias.

    A call whose served model matches none of its role's aliases (a direct-provider
    fallback) keeps the served name rather than a wrong alias.
    A successful call carries its perspective's critique and stress results.
    """
    registry = registry or get_model_registry_port()
    tables = [
        dict(getattr(router, name, None) or {}) for name in ("routing_ids", "fallback_routing_ids")
    ]
    primary = getattr(router, "primary_id", "") or ""
    cascades = getattr(router, "cascading_routing_ids", None) or {}
    quality = _perspective_quality(state)
    rows = []
    for call in recorder.calls:
        served = call.model_id.lstrip("~")
        aliases = [
            *cascades.get(call.role, ()),
            *(t.get(call.role) for t in (reversed(tables) if call.is_fallback else tables)),
            primary,
        ]
        alias = next(
            (a for a in aliases if a and registry.resolved_model_of(a) == served),
            call.model_id,
        )
        critique, survived = quality.get(call.role, (None, None)) if call.success else (None, None)
        rows.append(replace(
            call, model_id=alias, critique_score=critique, stress_test_pass=survived,
        ))
    return rows


async def _save_calls(store: CallTelemetryStorePort, rows: list[LLMCallTelemetry]) -> None:
    try:
        await store.record_calls(rows)
    except Exception as exc:
        degraded("call_telemetry.save", None, exc=exc)


def save_run_calls(router: Any, state: Any) -> asyncio.Task[None] | None:
    """Schedule the save of a run's calls, however the run ended. Never raises."""
    store = get_call_telemetry_store()
    recorder = getattr(router, "telemetry", None)
    if store is None or not isinstance(recorder, RunCallRecorder) or not recorder.calls:
        return None
    try:
        rows = leaderboard_rows(recorder, state, router)
    except Exception as exc:
        return degraded("call_telemetry.rows", None, exc=exc)
    return _in_background(_save_calls(store, rows))


def learn_from_run(
    learner: OnlineLearningPort | None,
    router: Any,
    state: Any,
    preset_id: str,
    mode: str,
) -> asyncio.Task[None] | None:
    """Schedule the learner update for a finished run, off the request path."""
    recorder = getattr(router, "telemetry", None)
    if learner is None or not isinstance(recorder, RunCallRecorder):
        return None
    events = run_arm_events(recorder, state, router)
    if not events:
        return None
    return _in_background(
        _learn(learner, events, dict(getattr(router, "routing_ids", None) or {}), preset_id, mode)
    )


__all__ = [
    "RunCallRecorder",
    "check_against_preset",
    "leaderboard_rows",
    "learn_from_run",
    "run_arm_events",
    "save_run_calls",
    "suggest_generator_routing",
]
