<!-- Generated: 2026-12-03 | Files scanned: 531 | Token estimate: ~400 -->

# Backend Structure — Reasoner

> Cut down in audit 8 (WS11-6): the hand-written per-file bodies had drifted (27 named files did not exist). This keeps only structure that `tests/unit/test_doc_paths.py` checks against the tree. For per-file detail load the folder map skill named below.

## Packages under `src/reasoner/`

| Package | Holds | Map skill |
|---------|-------|-----------|
| `api/` | FastAPI app, routes in `api/routes/`, SSE streaming, auth deps, middleware | `map-api` |
| `application/` | `pipeline.py`, `orchestrator.py`, `flows/`, `handlers/`, `services/` | `map-application` |
| `core/` | Constants, `settings.py`, `ports/`, `events/`, `aggregates/`, `parsing.py`, `sanitization.py` | `map-core` |
| `domain/` | `pipeline_state.py`, `preset_registry.py`, credits and pricing | `map-domain` |
| `infrastructure/` | `llm/` (registry, router, providers), `persistence/`, `search/`, `websocket/`, `widgets/` | `map-infrastructure` |
| `hypergate/` | Pre-router and its sub-agents | `map-hypergate` |
| `phases/` | Prompt modules, one per method plus shared helpers | `map-phases` |
| `subagents/` | Intra-phase sub-agents | `map-subagents` |
| `neuro/`, `healing/` | Long-term memory, self-healing | `map-neuro-healing` |

Several root-level modules in `src/reasoner/` (for example `pipeline.py`, `llm.py`, `clients.py`, `metrics.py`) are backward-compatibility shims that re-export the real module. Skill `map-reasoner-root` says which are shims.

## LLM Routing
Role-based routing lives in `src/reasoner/infrastructure/llm/router.py`; the model whitelist and `build_provider()` live in `src/reasoner/infrastructure/llm/registry.py`. Rules: skill `reasoner-model-routing`.

## Counts
`ui-next/src/lib/capabilities.generated.ts` and the `gen:` markers in `CLAUDE.md`.
