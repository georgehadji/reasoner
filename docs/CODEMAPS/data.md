<!-- Generated: 2026-12-03 | Files scanned: 533 | Token estimate: ~400 -->

# Data Models — Reasoner

> Cut down in audit 8 (WS11-6): the hand-written per-file bodies had drifted (27 named files did not exist). This keeps only structure that `tests/unit/test_doc_paths.py` checks against the tree. For per-file detail load the folder map skill named below.

## State
- `PipelineState`: `src/reasoner/domain/pipeline_state.py`, the canonical state model. Method-specific fields are `dict[str, Any]` read with `.get()` so older saved states still resume.
- `PipelineAggregate`: `src/reasoner/core/aggregates/pipeline.py`, event-sourced.

## Events and Persistence
- Domain events: `src/reasoner/core/events/domain_events.py`.
- Event store: `src/reasoner/infrastructure/persistence/event_store.py` (SQLite) and `postgres_store.py` (PostgreSQL).
- Snapshots and replay: `src/reasoner/infrastructure/persistence/snapshots.py`, covered by `tests/unit/test_snapshot_replay_sqlite.py`.
- Credits: `src/reasoner/domain/credits.py`.

## Presets
`src/reasoner/domain/preset_registry.py`. Western-only twins are generated into `src/reasoner/domain/preset_registry_western.py` by `scripts/gen_western_presets.py`; do not edit that file by hand.

## Frontend Types
`ui-next/src/lib/types.ts`.

## Schemas
Database migrations are under `migrations/`. Skill `map-ops` describes them.
