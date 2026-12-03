"""Evolution Agent stage 2: rank harness components by failure and waste.

Reads a ``HarnessScorecard`` and flags phases whose primary model falls back
often or whose graded outputs fail often. Ranked by failure rate times the
money the phase spent, so a costly phase that fails outranks a cheap one that
fails as often. Pure: no I/O. See docs/CODE_AS_HARNESS_ENHANCEMENT_PLAN.md #4.
"""

from __future__ import annotations

from dataclasses import dataclass

from reasoner.core.evolution_constants import (
    EVOLUTION_FALLBACK_RATE_THRESHOLD,
    EVOLUTION_MIN_CALLS,
    EVOLUTION_QUALITY_PASS_FLOOR,
)
from reasoner.domain.harness_metrics import HarnessScorecard


@dataclass(frozen=True)
class HarnessFinding:
    """One harness component that fails often enough to look at."""

    preset: str
    phase: str
    model: str
    kind: str  # "fallback" | "quality"
    rate: float  # fallback rate, or quality failure rate
    calls: int
    cost_usd: float


def diagnose(scorecard: HarnessScorecard) -> list[HarnessFinding]:
    """Findings for every phase over a threshold, worst first."""
    findings: list[HarnessFinding] = []
    for preset in scorecard.presets.values():
        for pm in preset.phase_metrics:
            if pm.total_calls < EVOLUTION_MIN_CALLS:
                continue
            common = {
                "preset": preset.preset_name,
                "phase": pm.phase_name,
                "model": pm.model_id,
                "calls": pm.total_calls,
                "cost_usd": pm.total_cost_usd,
            }
            if pm.fallback_rate >= EVOLUTION_FALLBACK_RATE_THRESHOLD:
                findings.append(HarnessFinding(kind="fallback", rate=pm.fallback_rate, **common))
            graded = pm.quality_passed_count + pm.quality_failed_count
            failing = pm.quality_pass_rate < EVOLUTION_QUALITY_PASS_FLOOR
            if graded >= EVOLUTION_MIN_CALLS and failing:
                findings.append(
                    HarnessFinding(kind="quality", rate=1 - pm.quality_pass_rate, **common)
                )
    return sorted(findings, key=lambda f: (-f.rate * f.cost_usd, -f.rate))
