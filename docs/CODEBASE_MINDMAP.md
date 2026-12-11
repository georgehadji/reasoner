# CODEBASE_MINDMAP.md — Reasoner

> Short orientation. The long hand-written body this file used to carry had drifted from the tree and was cut in audit 8 (WS11-6).
> **Last updated:** 2026-12-11
> **Python source files:** 539 | **Models:** 203 | **Presets:** 102 | **Methods:** 25 | **Source of truth:** `scripts/update_mindmap_meta.py`

The counts on the line above are patched by `scripts/update_mindmap_meta.py`. The same numbers, plus the routable-model count, are in `ui-next/src/lib/capabilities.generated.ts`.

## Where Things Live

| Area | Folder | Map skill |
|------|--------|-----------|
| HTTP and SSE | `src/reasoner/api/` | `map-api` |
| Pipeline, flows, handlers, services | `src/reasoner/application/` | `map-application` |
| Constants, settings, ports, events | `src/reasoner/core/` | `map-core` |
| State, presets, pricing, credits | `src/reasoner/domain/` | `map-domain` |
| LLM registry and router, persistence, search | `src/reasoner/infrastructure/` | `map-infrastructure` |
| Request routing | `src/reasoner/hypergate/` | `map-hypergate` |
| Prompts | `src/reasoner/phases/` | `map-phases` |
| Sub-agents | `src/reasoner/subagents/` | `map-subagents` |
| Memory and self-healing | `src/reasoner/neuro/`, `src/reasoner/healing/` | `map-neuro-healing` |
| Frontend | `ui-next/` | `map-ui-next` |
| Tests | `tests/` | `map-tests` |

Skills live in `.claude/skills/`. Architecture rules: `CLAUDE.md` and `ARCHITECTURE_MINDMAP.md`. Per-method reference: `docs/METHODS.md`. Decisions: `docs/adr/`.

## Quick Start

```bash
python start_all.py                          # backend + frontend
uvicorn asgi:app --reload --port 8003        # backend only
npm --prefix ui-next run dev                 # frontend only
python -m pytest tests/ -v -m "not slow and not integration"
```
