"""Constants for the Evolution Agent (#4) — governed harness mutation.

Paper grounding: §3.5.2 (Evolution Agent), §3.5.3 (governed mutation).
"""

from __future__ import annotations

# ── Cross-lab diversity ──
# Minimum number of distinct training ecosystems Phase-2 must span.
EVOLUTION_MIN_CROSS_LAB_DIVERSITY: int = 2
# If the mutation removes a fallback chain, the terminal must be a different lab.
EVOLUTION_REQUIRE_CROSS_LAB_FALLBACK_TERMINAL: bool = True


# ── Diagnosis (stage 2) ──
# A phase needs this many calls in the window before its rates mean anything.
EVOLUTION_MIN_CALLS: int = 20
# A primary model that falls back on at least this share of calls is flagged.
EVOLUTION_FALLBACK_RATE_THRESHOLD: float = 0.25
# A phase whose graded outputs pass below this rate is flagged.
EVOLUTION_QUALITY_PASS_FLOOR: float = 0.6

# ── Proposal (stage 3) ──
# Bounded mutations per run (plan #4 risk: runaway mutation).
EVOLUTION_MAX_MUTATIONS_PER_RUN: int = 3
