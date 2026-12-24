"""ACR Phase 6 wiring (docs/plans/acr-implementation-plan.md §6.6, audit 8 WS12-4).

All in the fast suite: no LLM calls, SQLite in tmp_path, fake learners where
the test is about the guard rather than the sampler.
"""

from __future__ import annotations

import asyncio
import random
from collections import Counter
from dataclasses import make_dataclass
from types import SimpleNamespace

import pytest

from reasoner.application.services import online_learning as ol
from reasoner.application.services.adaptive_routing import AdaptiveRoutingService
from reasoner.application.services.online_learning import (
    RunCallRecorder,
    leaderboard_rows,
    learn_from_run,
    run_arm_events,
    save_run_calls,
)
from reasoner.core import model_policy
from reasoner.core.exceptions import ProviderCreditsExhaustedError
from reasoner.core.learning_guard import GENERATOR_ROLES, LAB_FLOOR
from reasoner.core.ports import metrics_port
from reasoner.core.ports.model_registry_port import get_model_registry_port
from reasoner.core.ports.online_learning_port import (
    get_online_learning_port,
    set_online_learning_port,
)
from reasoner.domain.core_types import CritiqueScore, ScenarioType, StressTestResult
from reasoner.domain.preset_core import get_preset_price_tier
from reasoner.domain.preset_registry import PRESETS
from reasoner.domain.telemetry import LLMCallTelemetry
from reasoner.infrastructure.learning.exploration import ExplorationPolicy
from reasoner.infrastructure.learning.online_learner import OnlineLearner
from reasoner.infrastructure.learning.posterior_store import SQLitePosteriorStore
from reasoner.infrastructure.llm.base import LLMError
from reasoner.infrastructure.llm.router import ProviderRouter
from reasoner.infrastructure.persistence.feedback_store import FeedbackEntry


def _call(model: str, role: str, *, success: bool = True, fallback: bool = False) -> LLMCallTelemetry:
    return LLMCallTelemetry(
        call_id="c", run_id="r", timestamp="2026-12-03T00:00:00Z",
        model_id=f"served/{model}", role=role, preset_id="p", method="m", phase=0,
        latency_ms=1.0, input_tokens=1, output_tokens=1, cost_usd=0.0,
        success=success, is_fallback=fallback,
    )


def _event(model: str, role: str, success: bool = True) -> LLMCallTelemetry:
    return LLMCallTelemetry(
        call_id="c", run_id="r", timestamp="t", model_id=model, role=role,
        preset_id="p", method="m", phase=0, latency_ms=1.0, input_tokens=1,
        output_tokens=1, cost_usd=0.0, success=success,
    )


class _FakeLearner:
    """OnlineLearningPort double whose picks the test controls."""

    def __init__(self, pick=None) -> None:
        self._pick = pick or (lambda role, cands: None)
        self.observed: list[LLMCallTelemetry] = []

    async def observe(self, events):
        self.observed.extend(events)
        return len(events)

    async def suggest(self, role, candidates):
        return self._pick(role, list(candidates))

    def stats(self):
        return {}


class _NoCandidatesRegistry:
    """Capability registry with no profiles: ACR keeps the preset, so any
    difference in the result comes from the learner alone."""

    def get_models_satisfying(self, constraints):
        return []

    def get_profile(self, model_id):
        return None


# ── Flags ────────────────────────────────────────────────────────────


@pytest.fixture
def _port_restored():
    yield
    set_online_learning_port(None)


@pytest.mark.parametrize("enabled,learning", [(False, False), (True, False), (False, True)])
def test_flags_off_never_constructs_the_learner(monkeypatch, _port_restored, enabled, learning):
    from reasoner import bootstrap
    from reasoner.infrastructure.learning import online_learner

    monkeypatch.setattr(bootstrap.settings, "ACR_ENABLED", enabled)
    monkeypatch.setattr(bootstrap.settings, "ACR_LEARNING_ENABLED", learning)

    def _boom(*a, **k):
        raise AssertionError("OnlineLearner constructed with learning off")

    monkeypatch.setattr(online_learner.OnlineLearner, "__init__", _boom)
    set_online_learning_port(_FakeLearner())  # a stale injection is cleared too
    bootstrap.init_online_learning()
    assert get_online_learning_port() is None


def test_flags_on_builds_a_store_backed_learner(monkeypatch, tmp_path, _port_restored):
    from reasoner import bootstrap

    monkeypatch.setattr(bootstrap.settings, "ACR_ENABLED", True)
    monkeypatch.setattr(bootstrap.settings, "ACR_LEARNING_ENABLED", True)
    monkeypatch.setattr(bootstrap.settings, "ACR_POSTERIOR_DB_PATH", str(tmp_path / "p.db"))
    bootstrap.init_online_learning()
    learner = get_online_learning_port()
    assert isinstance(learner, OnlineLearner)
    assert learner.stats()["store"] == "SQLitePosteriorStore"


def test_default_settings_keep_learning_off():
    """Defaults, read in a clean process so no test's env leaks in."""
    import subprocess
    import sys

    from tests.utils.subprocess_env import subprocess_env

    # subprocess_env puts src on PYTHONPATH: locally pytest gets it from pytest.ini,
    # which a child process does not read, so it could not import reasoner.
    env = {k: v for k, v in subprocess_env().items() if not k.startswith("ACR_")}
    out = subprocess.run(
        [sys.executable, "-c",
         "from reasoner.core.settings import settings as s;"
         "print(s.ACR_ENABLED, s.ACR_LEARNING_ENABLED, s.ACR_MODE)"],
        env=env, capture_output=True, text=True, check=True,
    ).stdout.split()[-3:]
    assert out == ["False", "False", "shadow"]


# ── Reward purity ────────────────────────────────────────────────────


def test_learner_refuses_feedback_store_as_reward_schema():
    with pytest.raises(ValueError, match="approval-shaped"):
        OnlineLearner(reward_schema=FeedbackEntry)


def test_learner_refuses_telemetry_extended_with_user_rating():
    rated = make_dataclass(
        "RatedTelemetry", [("user_score", float, 0.0)], bases=(LLMCallTelemetry,), frozen=True,
    )
    with pytest.raises(ValueError, match="user_score"):
        OnlineLearner(reward_schema=rated)


def test_learner_accepts_the_real_schema():
    OnlineLearner()  # LLMCallTelemetry carries no approval-shaped field


# ── Shared, persistent posteriors ────────────────────────────────────


async def test_posteriors_persist_and_are_shared_between_learners(tmp_path):
    store = SQLitePosteriorStore(str(tmp_path / "p.db"))
    a = OnlineLearner(store=store, exploration_policy=ExplorationPolicy(warmup_calls=2))
    b = OnlineLearner(store=store, exploration_policy=ExplorationPolicy(warmup_calls=2))

    await a.observe([_event("good", "constructive")] * 3)
    await b.observe([_event("bad", "constructive", success=False)] * 3)

    # Concurrent writers both count: increments, not overwrites.
    await asyncio.gather(
        a.observe([_event("good", "constructive")]),
        b.observe([_event("good", "constructive")]),
    )
    table = await store.load_all()
    assert table[("good", "constructive")][2] == 5
    assert table[("bad", "constructive")][2] == 3

    # A fresh learner (a restart, or a third worker) sees the same state.
    c = OnlineLearner(store=SQLitePosteriorStore(str(tmp_path / "p.db")),
                      exploration_policy=ExplorationPolicy(warmup_calls=2))
    picks = Counter([await c.suggest("constructive", ["good", "bad"]) for _ in range(40)])
    assert picks["good"] > 30
    assert c.stats()["total_observations"] == 8


async def test_store_outage_degrades_to_per_worker_and_counts(monkeypatch):
    sites: list[str] = []
    monkeypatch.setattr(metrics_port, "_DEGRADATION_COUNTER", sites.append)

    class _Down:
        async def apply(self, observations):
            raise ConnectionError("store down")

        async def load_all(self):
            raise ConnectionError("store down")

    learner = OnlineLearner(store=_Down(), exploration_policy=ExplorationPolicy(warmup_calls=1))
    assert await learner.observe([_event("m1", "constructive"), _event("m2", "constructive")]) == 2
    assert learner.stats()["store_degraded"] is True
    assert "acr_learning.posterior_store" in sites
    # Still learning, per-worker: the local posteriors took the update.
    assert learner.stats()["total_observations"] == 2
    assert await learner.suggest("constructive", ["m1", "m2"]) in {"m1", "m2"}


async def test_suggest_abstains_until_two_candidates_are_warmed_up():
    learner = OnlineLearner(exploration_policy=ExplorationPolicy(warmup_calls=3))
    await learner.observe([_event("a", "constructive")] * 3 + [_event("b", "constructive")] * 2)
    assert await learner.suggest("constructive", ["a", "b"]) is None
    await learner.observe([_event("b", "constructive")])
    assert await learner.suggest("constructive", ["a", "b"]) in {"a", "b"}


# ── Run → arm events ─────────────────────────────────────────────────


def _router(recorder: RunCallRecorder):
    return SimpleNamespace(
        telemetry=recorder,
        primary_id="prim",
        routing_ids={"constructive": "m-con", "destructive": "m-des"},
        fallback_routing_ids={"destructive": "m-fb"},
    )


def _state():
    def score(p, v):
        return CritiqueScore(perspective=p, logical_consistency=v, evidence_support=v,
                             failure_resilience=v, feasibility=v, bias_flags=[], steel_man="")
    return SimpleNamespace(
        scores=[score("constructive", 8.0), score("destructive", 2.0)],
        stress_results=[StressTestResult(ScenarioType.OPTIMAL, 0.9, perspective="constructive")],
        preset_name="multi-perspective-budget",
    )


def test_arm_events_use_aliases_one_per_arm_and_quality_only_on_success():
    rec = RunCallRecorder()
    rec.calls = [
        _call("x", "constructive"), _call("x", "constructive"),
        _call("y", "destructive", success=False),
        _call("z", "destructive", fallback=True),
        _call("w", "synthesis"),
    ]
    events = {(e.model_id, e.role): e for e in run_arm_events(rec, _state(), _router(rec))}
    assert set(events) == {
        ("m-con", "constructive"), ("m-des", "destructive"),
        ("m-fb", "destructive"), ("prim", "synthesis"),
    }
    con = events[("m-con", "constructive")]
    assert con.success and con.critique_score == 8.0 and con.stress_test_pass is True
    failed = events[("m-des", "destructive")]
    assert not failed.success and failed.critique_score is None
    assert events[("m-fb", "destructive")].critique_score == 2.0


def test_leaderboard_rows_keep_every_call_under_the_alias_that_served_it():
    """A call served by a model no alias of the role names keeps the served name;
    filing it under the role's alias would credit the wrong model."""
    served = {"m-con": "served/x", "m-des": "served/y", "m-fb": "served/z", "prim": "served/w"}
    registry = SimpleNamespace(resolved_model_of=lambda alias: served[alias])
    rec = RunCallRecorder()
    rec.calls = [
        _call("x", "constructive"), _call("x", "constructive"),
        _call("y", "destructive", success=False),
        _call("z", "destructive", fallback=True),
        _call("w", "synthesis"),
        _call("other", "constructive"),
    ]
    rows = leaderboard_rows(rec, _state(), _router(rec), registry)
    assert [(r.model_id, r.critique_score) for r in rows] == [
        ("m-con", 8.0), ("m-con", 8.0), ("m-des", None), ("m-fb", 2.0), ("prim", None),
        ("served/other", 8.0),
    ]
    # A run that failed before it had a state still keeps its calls.
    assert len(leaderboard_rows(rec, None, _router(rec), registry)) == 6


class _Model:
    """A provider that answers *reply*, or raises it."""

    def __init__(self, model: str, reply) -> None:
        self.model, self.reply = model, reply

    async def complete_with_retry(self, *_args, **_kw):
        if isinstance(self.reply, Exception):
            raise self.reply
        return self.reply

    complete_once = complete_with_retry


@pytest.mark.parametrize(
    ("reply", "circuit_open", "kept"),
    [
        ("  ", False, [("v/bad", False, "empty"), ("v/ok", True, None)]),
        (LLMError("boom"), False, [("v/bad", False, "error"), ("v/ok", True, None)]),
        ("never sent", True, [("v/ok", True, None)]),
        (ProviderCreditsExhaustedError("402"), False, []),  # run-fatal: no fallback
    ],
    ids=["empty", "error", "circuit-open", "no-credit"],
)
async def test_only_the_models_own_failures_count_against_it(
    monkeypatch, reply, circuit_open, kept
):
    from unittest.mock import AsyncMock

    def breaker(name):
        shut = circuit_open and name == "llm:v/bad"
        return SimpleNamespace(
            can_execute=AsyncMock(return_value=not shut), record_success=AsyncMock(),
            record_failure=AsyncMock(), release=AsyncMock(), state="closed",
        )

    monkeypatch.setattr("reasoner.circuit_breaker.get_circuit_breaker", breaker)
    rec = RunCallRecorder()
    router = ProviderRouter(
        primary=_Model("v/bad", reply), fallback_table={"scoring": _Model("v/ok", "fine")},
        telemetry=rec, direct_fallback=False,
    )
    await router.call("scoring", "s", "u")
    assert [(c.model_id, c.success, c.fallback_reason) for c in rec.calls] == kept


async def test_cascade_calls_are_recorded_under_the_real_role_and_alias(monkeypatch):
    from reasoner.domain.pipeline_state import PipelineState
    from reasoner.infrastructure.llm import registry as registry_mod
    from reasoner.infrastructure.llm.executor import LLMExecutor

    replies = {"cheap": "", "strong": "good answer"}
    monkeypatch.setattr(registry_mod, "build_provider", lambda a: _Model(f"served/{a}", replies[a]))
    rec = RunCallRecorder()
    router = ProviderRouter(
        primary=_Model("served/prim", "unused"), telemetry=rec, run_id="r1", preset_id="coding-budget",
        cascading_routing={"coding_generate": ["cheap", "strong"]},
    )
    executor = LLMExecutor(
        router=router, phase_configs={}, token_cache=None, caching_enabled=False,
        cascading_routing=router.cascading_routing, cascading_quality_check=False,
    )
    await executor.execute(
        role="coding_generate", system_prompt="S", user_prompt="P", state=PipelineState(problem="q"),
    )
    registry = SimpleNamespace(resolved_model_of=lambda alias: f"served/{alias}")
    rows = leaderboard_rows(rec, None, router, registry)
    assert [(r.model_id, r.role, r.success, r.run_id, r.preset_id) for r in rows] == [
        ("cheap", "coding_generate", False, "r1", "coding-budget"),
        ("strong", "coding_generate", True, "r1", "coding-budget"),
    ]
    # The learner scores the role's alias, which a cascade never calls.
    assert run_arm_events(rec, None, router) == []


async def test_a_store_that_cannot_open_its_file_leaves_no_thread_behind(tmp_path):
    import sqlite3
    import threading

    from reasoner.infrastructure.telemetry.call_telemetry_store import SQLiteCallTelemetryStore

    bad = tmp_path / "bad.db"
    bad.write_bytes(b"not a database" * 100)
    before = set(threading.enumerate())
    with pytest.raises(sqlite3.DatabaseError):
        await SQLiteCallTelemetryStore(str(bad)).record_calls([_call("x", "scoring")])
    for thread in set(threading.enumerate()) - before:
        thread.join(timeout=5)
        assert not thread.is_alive()


async def test_a_store_that_cannot_write_costs_the_rows_and_not_the_run(monkeypatch):
    from reasoner.core.ports.telemetry_port import set_call_telemetry_store

    class _Broken:
        async def record_calls(self, events):
            raise OSError("disk full")

    sites = []
    monkeypatch.setattr(ol, "degraded", lambda site, fb, **kw: sites.append(site) or fb)
    rec = RunCallRecorder()
    rec.calls = [_call("x", "constructive")]
    assert save_run_calls(_router(rec), None) is None  # nothing bound
    set_call_telemetry_store(_Broken())
    try:
        await save_run_calls(_router(rec), None)
        assert save_run_calls(None, None) is None
    finally:
        set_call_telemetry_store(None)
    assert sites == ["call_telemetry.save"]


async def test_call_store_window_and_prune_cut_at_the_hour_not_the_day(tmp_path):
    """Stored times have a "T" and SQLite's datetime() a space, so as text every
    row of the cutoff's day passed as newer than the cutoff."""
    from dataclasses import replace
    from datetime import UTC, datetime, timedelta

    from reasoner.infrastructure.telemetry.call_telemetry_store import SQLiteCallTelemetryStore

    def at(call_id: str, **ago) -> LLMCallTelemetry:
        stamp = (datetime.now(UTC) - timedelta(**ago)).strftime("%Y-%m-%dT%H:%M:%SZ")
        return replace(_call("x", "scoring"), call_id=call_id, timestamp=stamp)

    store = SQLiteCallTelemetryStore(str(tmp_path / "calls.db"))
    # Two seconds past the cutoff: the same calendar day unless it is midnight.
    await store.record_calls([at("new", minutes=1), at("old", hours=24, seconds=2)])
    assert (await store.query_model_role_stats("served/x", "scoring", 24)).total_calls == 1
    assert await store.prune_older_than(1) == 1
    assert [r["call_id"] for r in await store.get_recent_calls()] == ["new"]


async def test_learn_from_run_observes_off_path_and_ignores_plain_routers():
    learner = _FakeLearner()
    rec = RunCallRecorder()
    rec.calls = [_call("x", "constructive")]
    task = learn_from_run(learner, _router(rec), _state(), "multi-perspective-budget", "advisory")
    assert task is not None
    await task
    assert [(e.model_id, e.role) for e in learner.observed] == [("m-con", "constructive")]

    plain = SimpleNamespace(telemetry=None, routing_ids={}, fallback_routing_ids={}, primary_id="")
    assert learn_from_run(learner, plain, _state(), "p", "shadow") is None
    assert learn_from_run(None, _router(rec), _state(), "p", "shadow") is None


async def test_postflight_feeds_the_learner():
    from reasoner.application.orchestrator import PipelineOrchestrator

    learner = _FakeLearner()
    orch = PipelineOrchestrator(SimpleNamespace(), SimpleNamespace(), learner=learner)
    rec = RunCallRecorder()
    rec.calls = [_call("x", "constructive")]
    state = SimpleNamespace(
        final_solution=None, conversation_id=None, preset_name="multi-perspective-budget",
        scores=[], stress_results=[], meta=SimpleNamespace(method="m"),
    )
    await orch.postflight(state, SimpleNamespace(problem="q"), router=_router(rec))
    await asyncio.gather(*ol._BACKGROUND)
    assert [(e.model_id, e.role) for e in learner.observed] == [("m-con", "constructive")]


# ── Modes ────────────────────────────────────────────────────────────


def _routing(preset_id: str) -> dict[str, str]:
    p = PRESETS[preset_id]
    return {"primary": p["primary_id"], **p.get("routing", {})}


def _gens(routing):
    return {r: m for r, m in routing.items() if r in GENERATOR_ROLES and m}


def _reverse(role, cands):
    return cands[-1] if cands else None


async def test_shadow_never_changes_the_routed_model():
    static = _routing("multi-perspective-budget")
    svc = AdaptiveRoutingService(
        registry=_NoCandidatesRegistry(), mode="shadow", learner=_FakeLearner(_reverse),
    )
    routed = await svc.select_routing_table(list(static), static, "multi-perspective-budget")
    assert routed == static
    assert svc.learning_suggestion  # it did have an opinion, and it was not applied


async def test_advisory_exposes_but_does_not_apply_the_suggestion():
    static = _routing("multi-perspective-budget")
    svc = AdaptiveRoutingService(
        registry=_NoCandidatesRegistry(), mode="advisory", learner=_FakeLearner(_reverse),
    )
    plan = await svc.select_routing_plan(list(static), static, preset_id="multi-perspective-budget")
    assert plan.routing == static
    assert plan.learning_suggestion
    assert set(plan.learning_suggestion) <= GENERATOR_ROLES


def _dominant(labs: Counter) -> set[str]:
    return {lab for lab, n in labs.items() if n == max(labs.values())}


def _assert_legal(preset_id, static, routed, allowed):
    reg = get_model_registry_port()
    gens, base = _gens(routed), _gens(static)
    assert set(gens.values()) <= set(base.values()), "left the preset's generator set"
    for r in set(routed) - GENERATOR_ROLES:
        assert routed[r] == static[r], f"learner moved non-generator role {r}"
    if allowed is not None:
        assert all(reg.bloc_of(m) in allowed for m in routed.values() if m)
    floor = LAB_FLOOR.get(get_preset_price_tier(preset_id), 3)
    labs = {reg.vendor_of(m) for m in gens.values()}
    assert len(labs) >= min(floor, len({reg.vendor_of(m) for m in base.values()}))
    scorer = routed.get("scoring")
    if scorer and gens:
        dominant = _dominant(Counter(reg.vendor_of(m) for m in gens.values()))
        base_dominant = _dominant(Counter(reg.vendor_of(m) for m in base.values()))
        if reg.vendor_of(static["scoring"]) not in base_dominant:
            assert reg.vendor_of(scorer) not in dominant


_LEARNABLE = sorted(p for p in PRESETS if len(_gens(_routing(p))) >= 2)


@pytest.mark.parametrize("preset_id", _LEARNABLE)
async def test_adaptive_never_violates_cross_lab_or_western(preset_id):
    """Property-style: an adversarial learner (random picks) against every
    preset with learnable roles, inside and outside a Western restriction."""
    rng = random.Random(preset_id)
    static = _routing(preset_id)
    for allowed in (None, model_policy.WESTERN_BLOCS):
        for _ in range(6):
            learner = _FakeLearner(lambda role, c: rng.choice([*c, None]) if c else None)
            svc = AdaptiveRoutingService(
                registry=_NoCandidatesRegistry(), mode="adaptive", learner=learner,
            )
            with model_policy.restrict_blocs(allowed):
                routed = await svc.select_routing_table(list(static), static, preset_id)
            if svc.learning_suggestion and routed != static:
                _assert_legal(preset_id, static, routed, allowed or model_policy.run_blocs(preset_id))
            else:
                assert routed == static


async def test_adaptive_applies_a_legal_suggestion():
    """Non-vacuity: the property test above is not passing because nothing
    is ever applied."""
    applied = 0
    for preset_id in _LEARNABLE:
        static = _routing(preset_id)
        svc = AdaptiveRoutingService(
            registry=_NoCandidatesRegistry(), mode="adaptive", learner=_FakeLearner(_reverse),
        )
        routed = await svc.select_routing_table(list(static), static, preset_id)
        applied += routed != static
    assert applied > 0
