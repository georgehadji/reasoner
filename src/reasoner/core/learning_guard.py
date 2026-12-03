"""Invariant: the online learner's reward signal must never depend on user approval.

Mirrors application/services/harness_guard.check_mutation_invariants — same
(ok, reason) shape, same "fail the check, don't fail silently" contract. Lives
in core/, not application/services/, because its only caller
(infrastructure/learning/online_learner.OnlineLearner.__init__) is
infrastructure — the Dependency Rule forbids infrastructure importing
application, and core has no outer dependencies, so this is the correct home
for a pure check both layers can reach.

WHY THIS EXISTS
===============
Sycophancy in deployed models is widely understood to emerge from optimising on
human approval. compute_reward() (infrastructure/learning/quality_signals.py)
deliberately reads only completion, JSON validity, critique score, and
stress-test survival — never a user rating. FeedbackStore
(infrastructure/persistence/feedback_store.py) is one import away from
ThompsonSampler.update(), and wiring them together is exactly the kind of
change that reads as an obvious improvement in review. This guard makes the
absence a checked invariant instead of an accident.

See docs/SYCOPHANCY_MITIGATION.md §3.1 and docs/plans/sycophancy-mitigation.md
workstream W5.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable, Mapping

# Field names that would mean a user-supplied approval signal is feeding the
# learner. Checked against the telemetry dataclass's own field names, not
# against a runtime value — this catches the wiring before it ever runs.
_APPROVAL_FIELD_NAMES = frozenset({
    "rating", "upvote", "downvote", "thumbs", "user_score",
    "feedback", "satisfaction", "nps", "stars", "approval",
})


def check_reward_signal_purity(telemetry_field_names: frozenset[str]) -> tuple[bool, str]:
    """Reject a telemetry schema that carries a user-approval-shaped field.

    Args:
        telemetry_field_names: field names of the dataclass compute_reward()
            is called with (e.g. ``frozenset(LLMCallTelemetry.__dataclass_fields__)``).

    Returns:
        (ok, reason) — False + reason if an approval-shaped field is present.
    """
    hit = telemetry_field_names & _APPROVAL_FIELD_NAMES
    if hit:
        return False, (
            f"Telemetry schema carries approval-shaped field(s) {sorted(hit)}. "
            "The online learner must optimise on process quality (completion, "
            "JSON validity, critique score, stress-test survival), never on user "
            "approval — that is the mechanism sycophancy is trained by. Route "
            "user feedback to analytics, not to the reward signal."
        )
    return True, ""


# Phase 2 generator roles: the only roles the learner may re-assign, and the
# roles the cross-lab rules count. BlocDiversityConstraint reads the same set.
GENERATOR_ROLES = frozenset({
    "constructive", "destructive", "systemic", "minimalist",
    "empirical", "financial", "environmental", "ethical",
    "technical", "practical",
    "opening", "generator",
    "expert_1", "expert_2", "expert_3", "expert_4",
})

# Minimum distinct generator labs per tier (CLAUDE.md §5 Model Routing Philosophy).
LAB_FLOOR = {"budget": 3, "premium": 4}


def _dominant_labs(gens: Mapping[str, str], lab_of: Callable[[str], str]) -> set[str]:
    counts = Counter(lab_of(m) for m in gens.values())
    top = max(counts.values(), default=0)
    return {lab for lab, n in counts.items() if n == top}


def check_learned_assignment(
    learned: Mapping[str, str],
    preset: Mapping[str, str],
    *,
    lab_of: Callable[[str], str],
    bloc_of: Callable[[str], str],
    served_of: Callable[[str], str],
    allowed_blocs: frozenset[str] | None,
    min_labs: int,
) -> tuple[bool, str]:
    """Refuse a learned role -> model assignment that is worse than the preset's.

    The rule is "never worse than the preset", so a preset already below a
    floor is not made illegal. Refused when the assignment:
      (a) puts a generator role on a model the preset does not assign to a
          generator role (the preset's allowed models; also keeps its tier),
      (b) uses any model whose bloc the run excludes (Western-only),
      (c) spans fewer generator labs than min(min_labs, preset's own count),
      (d) puts the scorer in a dominant generator lab when the preset does not,
      (e) gives two generator roles one served model when the preset does not.

    Returns:
        (ok, reason) — False + reason on the first rule broken.
    """
    gens = {r: m for r, m in learned.items() if r in GENERATOR_ROLES and m}
    base = {r: m for r, m in preset.items() if r in GENERATOR_ROLES and m}

    outside = sorted(set(gens.values()) - set(base.values()))
    if outside:
        return False, f"generator model(s) {outside} are not in the preset's generator set"

    if allowed_blocs is not None:
        barred = sorted(m for m in learned.values() if m and bloc_of(m) not in allowed_blocs)
        if barred:
            return False, f"model(s) {barred} are outside the run's allowed blocs"

    labs = len({lab_of(m) for m in gens.values()})
    need = min(min_labs, len({lab_of(m) for m in base.values()}))
    if labs < need:
        return False, f"generator roles span {labs} lab(s); need {need}"

    scorer, base_scorer = learned.get("scoring"), preset.get("scoring")
    if scorer and gens and lab_of(scorer) in _dominant_labs(gens, lab_of) and not (
        base_scorer and base and lab_of(base_scorer) in _dominant_labs(base, lab_of)
    ):
        return False, f"scorer {scorer} shares the dominant generator lab"

    def _dup(g: Mapping[str, str]) -> bool:
        return len({served_of(m) for m in g.values()}) < len(g)

    if _dup(gens) and not _dup(base):
        return False, "two generator roles resolve to the same served model"

    return True, ""


__all__ = [
    "GENERATOR_ROLES",
    "LAB_FLOOR",
    "check_learned_assignment",
    "check_reward_signal_purity",
]
