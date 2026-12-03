"""Evolution Agent, stages 1-3: observe, diagnose, propose. It applies nothing.

1. Observe: read the ``HarnessScorecard`` for a telemetry window.
2. Diagnose: ``harness_diagnosis.diagnose`` ranks failing phases.
3. Propose: for a phase whose primary model falls back often, propose making
   the preset's fallback the primary. Each proposal is a ``HarnessMutation``
   checked by ``harness_guard.check_mutation_invariants``; one the guard
   rejects is not proposed.

The run writes one JSON file under ``audit/harness_mutations/`` for a person
to read. Stages 4 and 5 (replaying a candidate against held-out problems,
which makes billed model calls, and promoting it) are not built: they need
separate approval (docs/CODE_AS_HARNESS_ENHANCEMENT_PLAN.md #4). Never run
inside a user request.

    python -m reasoner.healing.evolution_agent --window-days 7
"""

from __future__ import annotations

import argparse
import asyncio
import json
from dataclasses import asdict
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from reasoner.application.services.harness_guard import check_mutation_invariants
from reasoner.application.services.scorecard_service import ScorecardService
from reasoner.core.evolution_constants import EVOLUTION_MAX_MUTATIONS_PER_RUN
from reasoner.domain.harness_metrics import HarnessMutation
from reasoner.domain.preset_core import PipelinePreset
from reasoner.domain.preset_registry import get_preset
from reasoner.healing.harness_diagnosis import HarnessFinding, diagnose

DEFAULT_OUT_DIR = Path("audit/harness_mutations")


def propose(finding: HarnessFinding, preset: PipelinePreset) -> dict[str, Any] | None:
    """A guarded swap of primary and fallback for a fallback-heavy role, or None.

    Only a phase whose name is a routing role with its own fallback has a
    concrete change to propose; anything else stays a finding.
    """
    if finding.kind != "fallback":
        return None
    role = finding.phase
    primary = preset.routing.get(role)
    fallback = preset.fallback_routing.get(role)
    if not primary or not fallback or primary == fallback:
        return None
    current, proposed = [primary, fallback], [fallback, primary]
    mutation = HarnessMutation(
        target=f"preset:{preset.id}.{role}",
        component="routing",
        failure_mode=f"{primary} fell back on {finding.rate:.0%} of {finding.calls} calls",
        predicted_effect=f"{fallback} as primary removes most fallbacks and their wasted calls",
        invariant_preserved="the role keeps a fallback from another lab",
        rollback=f"routing[{role!r}]={primary!r}, fallback_routing[{role!r}]={fallback!r}",
        # Routing changes which model is billed, so a person approves it.
        risk_tier="cost",
    )
    try:
        accepted, _reason = check_mutation_invariants(mutation, current, proposed)
    except ValueError:  # an alias the registry no longer knows: nothing safe to propose
        return None
    if not accepted:
        return None
    return {"mutation": mutation.to_dict(), "current": current, "proposed": proposed}


async def run_evolution(
    scorecard_service: ScorecardService,
    *,
    window_days: int | None = None,
    out_dir: Path = DEFAULT_OUT_DIR,
    now: datetime | None = None,
) -> Path:
    """Run stages 1-3 and write the report; returns its path."""
    now = now or datetime.now(UTC)
    scorecard = await scorecard_service.get_scorecard(window_days)
    findings = diagnose(scorecard)
    proposals: list[dict[str, Any]] = []
    seen: set[str] = set()
    for finding in findings:
        if len(proposals) >= EVOLUTION_MAX_MUTATIONS_PER_RUN:
            break
        try:
            preset = get_preset(finding.preset)
        except ValueError:  # telemetry for a preset since removed
            continue
        proposal = propose(finding, preset)
        # One phase can appear once per model set; propose each change once.
        if proposal is not None and proposal["mutation"]["target"] not in seen:
            seen.add(proposal["mutation"]["target"])
            proposals.append(proposal)

    out_dir.mkdir(parents=True, exist_ok=True)
    path = out_dir / f"{now.strftime('%Y%m%dT%H%M%SZ')}.json"
    report = {
        "generated_at": now.isoformat(),
        "window_days": scorecard.window_days,
        "total_runs": scorecard.total_runs,
        "applied": False,  # stages 4-5 are not built; nothing here is live
        "findings": [asdict(f) for f in findings],
        "proposals": proposals,
    }
    path.write_text(json.dumps(report, indent=2), encoding="utf-8")
    return path


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--window-days", type=int, default=None)
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT_DIR)
    args = parser.parse_args(argv)

    from reasoner.core.ports.model_registry_port import set_model_registry_port
    from reasoner.infrastructure.llm.registry import RegistryAdapter

    set_model_registry_port(RegistryAdapter())
    path = asyncio.run(
        run_evolution(ScorecardService(), window_days=args.window_days, out_dir=args.out)
    )
    print(path)


if __name__ == "__main__":
    main()
