# Verbalized Sampling (VS)

Verbalized Sampling asks a model for several candidates, each with a stated
probability, instead of one answer. Two places in the pipeline use it today:

| Where | What it does | Tuning |
|---|---|---|
| Brainstorming (`phases/brainstorming.py`, `vs_generation_prompt`; driven by `application/flows/brainstorming_phases.py`) | Each round asks for k ideas with probabilities and keeps the tail below a threshold, so later rounds explore less likely ideas. | `core/vs_constants.py` |
| Multi-perspective critique (`phases/multi_perspective.py`) | Asks for up to `VS_K_CRITIQUE_HYPOTHESES` independent failure hypotheses across all candidates, and seeds stress testing with the top `VS_CRITIQUE_STRESS_SEED_TOP_N`. | `core/vs_constants.py` |

## What was removed

A separate VS stage library (probe generation, decomposition, coverage audit,
generation with an NLI gate, calibration, claim extraction, verification routing,
conflict surfacing, behavioral audit), its feature flags, its deployment profiles and
the radiology, legal and aerospace verticals were deleted on 2026-12-02 (audit 8,
decision D5). No request path called any of it, although this page described it as
integrated behind feature flags. Wiring it in would be a new feature with its own plan.
The code is in git history before that date.
