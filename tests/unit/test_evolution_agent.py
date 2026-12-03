"""Evolution Agent stages 1-3 (docs/CODE_AS_HARNESS_ENHANCEMENT_PLAN.md #4)."""

from __future__ import annotations

import json
from datetime import UTC, datetime

import pytest

from reasoner.application.services import harness_guard
from reasoner.core.evolution_constants import EVOLUTION_MAX_MUTATIONS_PER_RUN
from reasoner.domain.harness_metrics import HarnessScorecard, PhaseMetrics, PresetScorecard
from reasoner.domain.preset_core import PipelinePreset
from reasoner.healing import evolution_agent
from reasoner.healing.harness_diagnosis import HarnessFinding, diagnose

PRESET = PipelinePreset(
    id="p-budget",
    method="multi_perspective",
    primary_id="gpt-5-mini",
    routing={"scoring": "gpt-5-mini", "synthesis": "claude-opus"},
    fallback_routing={"scoring": "deepseek-v3"},
)


def _phase(name: str, *, calls=40, fallbacks=0, passed=0, failed=0, cost=1.0) -> PhaseMetrics:
    return PhaseMetrics(
        phase_name=name, model_id="m", total_calls=calls, total_cost_usd=cost,
        fallback_count=fallbacks, quality_passed_count=passed, quality_failed_count=failed,
    )


def _scorecard(*phases: PhaseMetrics) -> HarnessScorecard:
    return HarnessScorecard(
        presets={"p-budget": PresetScorecard(preset_name="p-budget", phase_metrics=list(phases))}
    )


def test_diagnose_flags_failing_phases_worst_waste_first():
    findings = diagnose(_scorecard(
        _phase("scoring", fallbacks=20, cost=1.0),           # 50% fallback, cheap
        _phase("synthesis", passed=10, failed=30, cost=5.0),  # 75% failing, costly
        _phase("decomposition", calls=5, fallbacks=5),        # too few calls
        _phase("critique", fallbacks=2),                      # under threshold
    ))

    assert [(f.phase, f.kind) for f in findings] == [
        ("synthesis", "quality"),
        ("scoring", "fallback"),
    ]


def test_propose_swaps_primary_and_cross_lab_fallback():
    finding = HarnessFinding("p-budget", "scoring", "gpt-5-mini", "fallback", 0.5, 40, 1.0)

    proposal = evolution_agent.propose(finding, PRESET)

    assert proposal is not None
    assert proposal["proposed"] == ["deepseek-v3", "gpt-5-mini"]
    assert proposal["mutation"]["risk_tier"] == "cost"
    assert proposal["mutation"]["target"] == "preset:p-budget.scoring"


def test_propose_drops_what_the_guard_rejects(monkeypatch):
    monkeypatch.setattr(harness_guard, "get_model_lab", lambda alias: "same-lab")
    finding = HarnessFinding("p-budget", "scoring", "gpt-5-mini", "fallback", 0.5, 40, 1.0)

    assert evolution_agent.propose(finding, PRESET) is None


@pytest.mark.parametrize("finding", [
    HarnessFinding("p-budget", "scoring", "m", "quality", 0.5, 40, 1.0),    # no concrete change
    HarnessFinding("p-budget", "synthesis", "m", "fallback", 0.5, 40, 1.0),  # role has no fallback
    HarnessFinding("p-budget", "perspectives", "m", "fallback", 0.5, 40, 1.0),  # not a role
])
def test_propose_needs_a_concrete_routing_change(finding):
    assert evolution_agent.propose(finding, PRESET) is None


class _Scorecards:
    def __init__(self, scorecard: HarnessScorecard):
        self._scorecard = scorecard

    async def get_scorecard(self, window_days=None):
        return self._scorecard


async def test_run_writes_a_report_and_applies_nothing(tmp_path, monkeypatch):
    roles = ["scoring", "synthesis", "decomposition", "classification", "fusion"]
    assert len(roles) > EVOLUTION_MAX_MUTATIONS_PER_RUN
    preset = PipelinePreset(
        id="p-budget", method="multi_perspective", primary_id="gpt-5-mini",
        routing=dict.fromkeys(roles, "gpt-5-mini"),
        fallback_routing=dict.fromkeys(roles, "deepseek-v3"),
    )
    monkeypatch.setattr(evolution_agent, "get_preset", lambda preset_id: preset)
    # The first role twice: one phase seen under two model sets is one proposal.
    scorecard = _scorecard(*[_phase(r, fallbacks=30) for r in [roles[0], *roles]])

    path = await evolution_agent.run_evolution(
        _Scorecards(scorecard), out_dir=tmp_path, now=datetime(2026, 12, 3, tzinfo=UTC)
    )

    report = json.loads(path.read_text(encoding="utf-8"))
    assert path.name == "20261203T000000Z.json"
    assert report["applied"] is False
    assert len(report["findings"]) == len(roles) + 1
    targets = [p["mutation"]["target"] for p in report["proposals"]]
    assert targets == [f"preset:p-budget.{r}" for r in roles[:EVOLUTION_MAX_MUTATIONS_PER_RUN]]
    assert preset.routing[roles[0]] == "gpt-5-mini"  # the preset itself is untouched
