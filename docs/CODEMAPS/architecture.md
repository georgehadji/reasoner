<!-- Generated: 2026-12-11 | Files scanned: 539 | Token estimate: ~400 -->

# Architecture — Reasoner

> Cut down in audit 8 (WS11-6): the hand-written per-file bodies had drifted (27 named files did not exist). This keeps only structure that `tests/unit/test_doc_paths.py` checks against the tree. For per-file detail load the folder map skill named below.

## System Type
Monorepo: Python backend (FastAPI, `asgi.py`) plus a Next.js frontend (`ui-next/`).

## Run Locally
- Backend: `uvicorn asgi:app --reload --host 0.0.0.0 --port 8003`
- Frontend: `npm --prefix ui-next run dev` on port 3000
- Both: `python start_all.py`
- CLI and headless: `main.py`, `src/reasoner/headless.py`
- Persistence: SQLite event store by default, PostgreSQL optional (`src/reasoner/infrastructure/persistence/postgres_store.py`)

## Layers
`domain/` and `core/` are the dependency-free core. `application/` depends on `core/ports`, not on `infrastructure/` concretes. `infrastructure/` and `api/` are adapters. Enforced by `.importlinter` and `tests/architecture/test_layer_boundaries.py`. See `CLAUDE.md` section 1.

## Request Flow
HyperGate (`src/reasoner/hypergate/`) routes a request to DIRECT, WEB_SEARCH or PIPELINE. A pipeline run goes through the CQRS handlers in `src/reasoner/application/handlers/` to `src/reasoner/application/pipeline.py`, which runs the flow for the preset's method. Progress streams to the UI over SSE (`src/reasoner/api/streaming.py`).

## Where Each Folder Is Described
Skills `map-api`, `map-application`, `map-core`, `map-domain`, `map-infrastructure`, `map-hypergate`, `map-phases`, `map-subagents`, `map-neuro-healing`, `map-ui-next`, in `.claude/skills/`.

Counts of methods, presets and models: `ui-next/src/lib/capabilities.generated.ts`.
