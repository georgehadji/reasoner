# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

---

## 1. Project Overview

**Reasoner** (Adaptive Reasoning Architecture) is a production-grade AI reasoning orchestrator that decomposes complex problems into structured multi-phase pipelines, leverages <!-- gen:models -->228<!-- /gen --> directly registered model aliases (<!-- gen:reasoning_models -->180<!-- /gen --> for reasoning, <!-- gen:image_models -->48<!-- /gen --> for image generation) drawn from a <!-- gen:catalogue -->555<!-- /gen -->-model OpenRouter catalogue, from diverse training ecosystems in parallel, applies independent critique, stress-tests solutions, and synthesizes actionable recommendations with epistemic labeling (`VERIFIED` / `HYPOTHESIS` / `UNKNOWN`).

- **Version:** 2.2 (Python package 2.1.0) | **Python:** 3.12+ | **Frontend:** Next.js 16 / React 19 / TypeScript 5

> This is not a chatbot. Reasoning is a first-class engineering problem: classify → decompose → vet context → generate (parallel, cross-lab) → critique → stress-test → synthesize → epistemic label → action blueprint.

### Architecture Style

Hexagonal DDD + CQRS + Event Sourcing + WorkflowStrategy composition (`application/pipeline.py`'s `ReasonerPipeline` composes via a `flow_factory`/`LLMExecutor`, not mixins). `PipelineState` (~60 fields, `domain/pipeline_state.py`) is the primary state model. `PipelineAggregate` provides event-sourced replay (`infrastructure/persistence/snapshots.py`). This line previously read "verified working: snapshot + full-history replay both exercised". That was false and had no test behind it: `create_snapshot` wrote a `{state, version, timestamp}` wrapper that `_deserialize_state` splatted into `PipelineStateData`, which shares none of those field names, so every snapshot load raised `TypeError`. Fixed 2026-09-01 with `tests/unit/test_snapshot_replay_sqlite.py` covering both paths. Treat "verified" in this file as a claim needing a named test, not a note of intent.

**Dependency Rule (the Phase D decision, stated verbatim in three places):** N-tier for the outer ring, strict hexagonal for the inner ring. `domain/` and `core/` are a dependency-free functional core; `application/` may depend on `core/ports` but **not** on `infrastructure/` concretes; `infrastructure/` and `api/` are adapters.

The three enforcement points must not drift apart: `.importlinter` contract 1 (layers), `.importlinter` contract 2 (`application -> infrastructure`, ratcheted separately because contract 1 lists `application` *above* `infrastructure` and so permits that direction), and `tests/architecture/test_layer_boundaries.py` (AST; imports at any depth, plus `importlib.import_module("...")` literals). Contract 2 opened at 52 declared exceptions on 2026-09-17 and only falls; it also forbids the root shims (`reasoner.clients`, `llm`, `metrics`, `scraper`, `token_cache`) that re-export infrastructure, and every remaining line sits under a `# retire:` header naming its port and owner.

**Known violations (last verified 2026-12-01):** none in `domain/`. The last one, `domain/preset_core.py` reading `core/ports/model_registry_port.py` for preset key derivation, was retired by audit 8 WS1-1: `presets.required_env_vars()` reads the port at call time. Prior violations closed: `domain/preset_core.py`'s infra import (fixed pre-2026-08); `application/orchestrator.py`, `application/services/preset_service.py`, `application/services/pricing_service.py` importing `infrastructure.llm.registry` directly (fixed 2026-08 — now consume `core/ports/model_registry_port.py`, injected via `set_model_registry_port()` at `api/__init__.py`/`main.py`/`headless.py`). `application/flows/__init__.py` importing `api.serializers` — never existed, was a doc error. `api/streaming.py` bypassing CQRS — inaccurate as stated: it does route through `RunPipelineCommandHandler`; the handler's legacy non-streaming branch (`sse_emit=None`) is a separate, rarely-used code path, not a bypass.

---

## 2. Technology Stack

| Layer | Technology |
|-------|------------|
| Runtime | Python 3.12+, FastAPI 0.109+, uvicorn, Pydantic v2, httpx |
| LLM Routing | OpenRouter (primary, <!-- gen:catalogue -->555<!-- /gen --> catalogued models); <!-- gen:adapters -->8<!-- /gen --> direct adapters (Anthropic, OpenAI and Google as dedicated clients; Mistral, DeepSeek, xAI, Perplexity and Qwen through the OpenAI-compatible table in `providers/direct.py`). Kimi, GLM and MiniMax route via OpenRouter, not directly. Ollama is local and is handled in `registry.build_provider()`, not in the direct-adapter table |
| Search | Perplexity Sonar, Brave Search API, Tavily |
| Database | SQLite (event store), PostgreSQL (asyncpg), aiosqlite |
| Memory | Neuro L1/L2 tiered cache with embedding search |
| Security | Auth, rate limiter, circuit breaker, sanitization, prompt-injection defense, CSRF |
| Frontend | Next.js 16 (App Router), React 19, TypeScript 5, Tailwind CSS v4, Zustand v5, SWR v2, IndexedDB |

**Critical:** Tailwind CSS v4 does **NOT** use `tailwind.config.ts`. Config is CSS-native via `@import "tailwindcss"` in `globals.css`. Do not create `tailwind.config.ts`.

---

## 3. Project Structure

### 3.1 Folder → Skill Map (start here)

Every folder has a **map skill** in `.claude/skills/` listing what the folder contains and what each file does. Load the map for the folder you are about to touch instead of searching the tree.

| Task / area | Folder | Load skill |
|-------------|--------|------------|
| Endpoints, SSE streaming, auth deps, middleware, CSRF, billing routes, MCP tools | `src/reasoner/api/` | `map-api` |
| Pipeline behavior, reasoning flows and phase logic, CQRS handlers, event bus, services (routing, billing, metering, serializers, renderers) | `src/reasoner/application/` | `map-application` |
| Constants, token budgets, settings/env, hexagonal ports, domain events, aggregates, JSON parsing, sanitization | `src/reasoner/core/` | `map-core` |
| `PipelineState` fields, the <!-- gen:presets -->90<!-- /gen --> presets, pricing, credits, SaaS entities, ACR value objects, watermark domain | `src/reasoner/domain/` | `map-domain` |
| Adding a model or provider, routing and fallback, event stores and repos, Valkey/Redis, search adapters, code sandbox, widgets, websocket | `src/reasoner/infrastructure/` | `map-infrastructure` |
| Routing decision (DIRECT / WEB_SEARCH / PIPELINE), method classification, fast-path regexes | `src/reasoner/hypergate/` | `map-hypergate` |
| Writing or editing any prompt; per-method prompt modules | `src/reasoner/phases/` | `map-phases` |
| Intra-phase sub-agents (enhancement, decomposition, critique, search, synthesis) | `src/reasoner/subagents/` | `map-subagents` |
| Long-term memory, L1/L2 cache, compression, self-healing loop | `src/reasoner/neuro/`, `src/reasoner/healing/` | `map-neuro-healing` |
| Telling a shim from the real module; CLI and headless entry points; security, quality, utils, documents, VS verticals | `src/reasoner/` root + small packages | `map-reasoner-root` |
| Any UI change, proxy route, SSE hook, IndexedDB, styling | `ui-next/` | `map-ui-next` |
| Finding existing coverage, fixtures, markers, running subsets | `tests/` | `map-tests` |
| ADRs, CODEMAPS, environment variables, method and preset references, audits, plans | `docs/` | `map-docs` |
| CI gates and ratchets, git hooks, DB migrations, TypeScript SDK, benchmarks, deployment, root entry points | `scripts/`, `.github/`, `migrations/`, `sdk/`, repo root | `map-ops` |

**Task skills** (how to make a change, not where things live): `reasoner-pipeline` (add a reasoning method), `reasoner-model-routing` (whitelist, cross-lab rules, fallbacks), `reasoner-testing` (pytest patterns), `ara-add-preset`, `ara-add-provider`, `ara-add-perspective`, `ara-debug` (diagnose a failing phase), `verify` (run the app on fake models and try to break a change; use it before calling one done). A second, repo-level skill directory exists at `skills/`: `llm-routing-optimizer`, `reasoner-preset-manager`, `reasoner-test-generator`.

**Cross-folder work — the folders a change usually touches together:**

- *New reasoning method*: `map-phases` → `map-application` → `map-domain` (presets) → `map-hypergate` (routing letter) → `map-ui-next` (renderer and serializer surface) → `map-tests`.
- *New model or provider*: `map-infrastructure` (registry, router) → `map-domain` (presets, pricing) → `map-tests`.
- *New endpoint*: `map-api` → `map-application` (service or handler) → `map-ui-next` (proxy route under `src/app/api/`).
- *Anything billed*: `map-application` (`run_metering`, credits, spend limits) → `map-domain` (credits, spend ceilings) → `map-api` (`run_observability`).

**Directories with no map — generated or runtime, never edit:** `cache/`, `history/`, `uploads/`, `logs/`, `graphify-out/`, `.reports/`, `.benchmarks/`, `.hypothesis/`, `.ruff_cache/`, `.import_linter_cache/`, `.worktrees/`, `node_modules/`, `ui-next/.next/`, `sdk/typescript/dist/`.

### 3.2 Tree

```
src/reasoner/
├── api/                    # FastAPI HTTP/SSE endpoints
│   ├── __init__.py         # App factory, CORS, middleware, route mounting
│   ├── streaming.py        # Core SSE: run_stream(), run_followup_stream(), run_stream_cached()
│   ├── serializers.py      # SSE serialization by phase (_ser_0 through _ser_5)
│   ├── schemas.py          # Pydantic request/response models
│   ├── middleware.py       # Security headers, memory limits, timeouts
│   ├── auth_deps.py        # Auth dependencies with scoped permissions
│   ├── run_observability.py # CreditSink/PrometheusObserver bindings for run_metering.metered()
│   ├── mcp/                # MCP server (driving adapter, optional 'mcp' extra) — see docs/MCP.md
│   └── routes/             # Modular route handlers (includes routes/agent.py — bearer-key agent endpoints)
├── application/            # CQRS commands, queries, event bus, flows
│   ├── pipeline.py         # ReasonerPipeline orchestrator (real impl — pipeline.py root is a shim)
│   ├── orchestrator.py     # PipelineOrchestrator + preflight (HyperGate, preset resolution)
│   ├── flows/              # Phase functions bound to ReasonerPipeline by flow registry
│   ├── handlers/           # RunPipelineCommandHandler, ResumePipelineCommandHandler, etc.
│   └── services/           # PresetService, SearchService, RendererService
├── core/                   # Domain core: protocols, constants, settings, events, aggregates
│   ├── constants.py        # → re-exports constants_limits + constants_models
│   ├── constants_limits.py # Token budgets, timeouts, HyperGate thresholds, truncation
│   ├── settings.py         # Settings (pydantic-settings), dotenv load, CSRF/auth config
│   ├── ports/              # Hexagonal ports: LLMPort, SearchServicePort, FileSearchPort
│   ├── events/             # DomainEvent hierarchy + make_event() factory
│   └── aggregates/         # PipelineAggregate (event-sourced)
├── domain/                 # Business entities and declarative routing configs
│   ├── pipeline_state.py   # PipelineState (~60 fields) — canonical state model
│   ├── preset_core.py      # PipelinePreset, build_auto_preset(), _KNOWN_ROUTING_ROLES
│   └── preset_registry.py  # <!-- gen:presets -->90<!-- /gen --> preset configs with model routing and fallbacks
├── infrastructure/         # Adapters implementing Core ports
│   ├── llm/
│   │   ├── registry.py     # _MODEL_WHITELIST (<!-- gen:models -->228<!-- /gen --> aliases), _REGISTRY, build_provider()
│   │   ├── router.py       # ProviderRouter: role-based routing, fallback chain
│   │   └── providers/      # OpenAICompatibleProvider, OpenRouterProvider, etc.
│   ├── persistence/        # EventStore (SQLite), snapshots, postgres_store
│   └── websocket/          # WebSocket connection manager
├── hypergate/              # HyperGate pre-router: parallel sub-agents + TieBreaker
│   ├── hyperagent.py       # HyperGateAgent orchestrator + fast-path regexes
│   ├── base_sub_agent.py   # Abstract base with LRU caching
│   └── sub_agents/         # language, complexity, direct, web_detector, method, stakes, image_model_selector, tiebreaker
├── phases/                 # Prompt modules per method + shared helpers (_context, _prism, _shared, _universal)
├── subagents/              # Phase sub-agents (enhancement, decomposition, critique, synthesis, search)
├── neuro/                  # Long-term memory: L1/L2 tiered cache, compression, sessions
├── healing/                # Self-healing: introspection_engine, test_generation_engine
├── models.py               # Backward-compat shim → domain/pipeline_state.py + domain/models.py
└── pipeline.py             # Backward-compat shim → application/pipeline.py

ui-next/src/
├── app/                    # App Router (layout, page, providers, error, api routes)
├── components/             # chat/, layout/, phases/, ui/, widgets/
├── hooks/                  # usePipelineStream (SSE), useConversationHistory, useKeyboardShortcuts
├── lib/                    # api-client, db (IndexedDB), types, utils, security, markdown
└── stores/                 # app-store.ts (Zustand global state with persistence)

tests/                      # pytest suite (<!-- gen:test_files -->531<!-- /gen --> test_*.py files, recursive)
scripts/
└── update_mindmap_meta.py  # Patches live counts into ARCHITECTURE_MINDMAP.md (run manually — see §10)
```

---

## 4. Commands

### Development

```bash
python start_all.py                                          # backend + frontend
uvicorn asgi:app --reload --host 0.0.0.0 --port 8003        # backend only
cd ui-next && npm run dev                                    # frontend only
pip install -r requirements.txt                             # install deps
```

### Testing

```bash
python -m pytest tests/ -v                                  # all tests
python -m pytest tests/ -v -m "not slow and not integration"
pytest tests/ --cov=src/reasoner --cov-report=html
pytest -n auto --dist loadscope                             # parallel
```

`pytest.ini` sets no `-n`. Parallelism is named per invocation (`test.yml`,
`coverage.yml`, `self-healing-ci.yml`, both gates in `scripts/ci-local.sh`)
because `addopts` applied it to the integration lane too, where eight
concurrent pipelines killed the xdist controller. Keep `--dist loadscope`
alongside every `-n`: it pins which modules share a worker, which is what the
order-dependence sweep relies on (see the pytest-randomly note in
`requirements-dev.txt`).

**The `slow`/`integration` lane makes real, billed OpenRouter calls** and is
deselected by every enforced workflow, so it rots unless someone runs it. Run
it deliberately via the `integration-live` workflow (`workflow_dispatch`,
optional `-k` filter). The selection drifts; count it with
`pytest tests/ --collect-only -q -m "slow and integration"` rather than
trusting a number here. A 98-test real-call subset took 482.94s at `-n 4`
(measured 2026-09-06, not re-measured), so use the filter unless you mean the
whole lane. It fails fast if the `OPENROUTER_API_KEY` secret is
missing rather than skipping every test and reporting green.

### CLI

```bash
python main.py --list-presets
python main.py --list-models
python main.py --problem "..." --preset debate-premium
python main.py --problem-file problem.txt --output result.json --preset multi-perspective-premium
python main.py --problem "..." --sequential                 # for rate-limited providers
python main.py --save-state state.json --problem "..." && python main.py --resume state.json
```

### Frontend

```bash
cd ui-next && npm run dev
cd ui-next && npm run build
cd ui-next && npx tsc --noEmit
cd ui-next && npx playwright test
```

---

## 5. Key Architecture Details

### HyperGate Pre-Router

Every request passes through `HyperGateAgent` before any pipeline. Six sub-agents run **in parallel** (`_run_phase1`) with fail-safe fallback. The stakes detector runs only when `STAKES_POLICY_MODE` is `shadow` or `active`. An explicit preset other than the default skips the gate on a first turn. Real method names are never exposed to LLMs: only the opaque letters of `method_classifier._TAXONOMY` appear in sub-agent prompts and in the TieBreaker's context. Both prompts render their category list from that one table, so adding a method means adding a letter and its description there, never a name.

```
Problem → [LanguageDetector | ComplexityEstimator | DirectDetector | WebSearchDetector | MethodClassifier | StakesDetector]
                                                          ↓ TieBreaker
                        DIRECT (instant) | WEB_SEARCH (real-time) | PIPELINE (method auto-selected)
```

Fast-path order before sub-agents fire: short prompt → writing intent → realtime patterns → factual patterns.

### Core Pipeline Flow

```
HyperGate → Phase 0: Classification (task type, language)
          → Phase 1: Decomposition (≤5 sub-problems, failure modes)
          → Phase 2: Multi-Perspective Generation (parallel, cross-lab: constructive/destructive/systemic/minimalist)
          → Phase 3: Critique & Pruning (independent scoring 0–10, retains top-k)
          → Phase 4: Stress Testing (optimal / constraint-violation / adversarial)
          → Phase 5: Synthesis (VERIFIED/HYPOTHESIS/UNKNOWN + Action Blueprint)
```

### Reasoning Methods (<!-- gen:methods -->22<!-- /gen --> distinct)

| Method | Description |
|--------|-------------|
| **Orchestrated** | Default 6-phase multi-perspective |
| **Debate** | Adversarial opening, rebuttal, judge |
| **Jury** | Expert panel: generator, critic, verifier |
| **Research** | Up to 3 rounds of model-planned web searches, then a cited answer. The Prism loop exists behind `PRISM_RESEARCHER_ENABLED` and is off by default |
| **Scientific** | Hypothesis generation + falsification |
| **Socratic** | Elenchus questioning to expose assumptions |
| **Pre-Mortem** | Prospective failure analysis |
| **Bayesian** | Prior → likelihood → posterior belief updating |
| **Dialectical** | Hegelian thesis-antithesis-synthesis |
| **Analogical** | Cross-domain structure-mapping |
| **Delphi** | Structured expert consensus |
| **CoVE** | Chain-of-Verification: draft → verify → revise |
| **SoT** | Skeleton-of-Thought: skeleton → parallel solve → assemble |
| **ToT** | Tree-of-Thoughts: search + evaluate + backtrack |
| **PoT** | Program-of-Thoughts: executable code as reasoning |
| **Self-Discover** | Dynamic reasoning module composition |
| **Writing** | Cited article: sources, a model fact-check with one rewrite, link check |
| **Brainstorming** | Divergent idea generation |
| **Coding** | Generates a spec, code files, a security review and tests; runs neither the code nor the tests |
| **Article** | Long-form article generation |
| **Iterative-Critique** | Repeated critique-and-revise passes |
| **Self-Refine** | One model drafts, scores its own answer against a rubric, and revises until it reaches 9/10 or runs out of rounds or time; the score is self-assessed |

Every row is a distinct `method` value in `preset_registry.py`. Cross-Language,
Subagent and Image-Gen were removed on 2026-12-11: the translation pivot runs for
every method outside `NATIVE_LANGUAGE_METHODS`, the sub-agents are global flags, and images come from
`POST /api/generate-image`. A request naming one of their presets gets a 422 that
says why (`domain/preset_core.RETIRED_METHODS`); a saved run on one loads and
resumes as multi-perspective, the flow it ran. The count
is derived from `{p["method"] for p in PRESETS.values()}`, and
`scripts/update_mindmap_meta.py` writes that same count into the site and the
mindmaps (audit 8 D9). The number of prompt modules in `phases/` is not a
method count.

### Presets (<!-- gen:presets -->90<!-- /gen -->)

Every method has **Budget** (~$0.02/run) and **Premium** (~$0.15–$0.30/run) tiers. The UI orders Budget → Balanced → Premium, defaulting to the first (cheapest) method/preset.

Every base preset has a **Western-only** twin, `<method>-western-<tier>` (tag `western-only`), that uses only US and EU models. The twins are generated by `scripts/gen_western_presets.py` into `domain/preset_registry_western.py`; never edit that file by hand. Put fixes in the script's `OVERRIDES`. `tests/unit/test_preset_western.py` fails on drift. A request can also set `western_only: true`, or use the preset `auto-western-<tier>`. Twins allow 3 US voices in a 4-voice group, because Mistral is the only EU lab.

### Model Routing Philosophy

Cross-lab diversity prevents echo chambers:
- **Phase 2 (Perspectives):** ≥3 different labs in Budget, ≥4 in Premium
- **Scoring:** Scorer must be from a different ecosystem than the dominant generator
- **Fallbacks:** Fail to cross-lab equivalent, never blindly to preset primary

### Key Invariants

- Method-specific state uses `dict[str, Any]` fields with `field(default_factory=dict)`. Always access via `.get()`, never direct subscript — enables `--resume` with older state files.
- All LLM responses parsed via `parsing.extract_json()`, never direct `json.loads`.
- `sanitize_for_prompt()` must gate all user-supplied text before it enters any prompt. It **blocks** (raises) on a match — correct for a fresh user instruction. For *replayed* text (prior turns from a caller, recalled memory) use `neutralize_for_replay()` instead, which strips and reports without rejecting; blocking there would refuse an empty first-turn synthesis and refuse our own output containing a phrase like "System:".
- `CSRF_ENFORCE_BACKEND=false` in CI envs (no `CSRF_SECRET` available).

**Propagation resistance** (docs/MIND_VIRUS_MITIGATION.md; tests/test_mind_virus_resistance.py). These four hold today and are load-bearing — the first two by *omission*, so a refactor can break them silently:

- **Recalled Neuro memory never enters a system prompt.** It is injected at user-message position via `build_memory_context()`, wrapped, with provenance. Papadopoulos et al. (arXiv:2608.10218) measure ~88% of successful propagation as memory re-entering the *instruction* channel vs ~12% otherwise. Moving it is the single most damaging change available here.
- **Phase-2 generators are blind to each other.** `perspective_prompt()` must never receive a sibling's output; a "let perspectives see each other for coherence" change converts the topology from separate to fully-connected, which is where viruses spread best.
- **Every phase/subagent system prompt is hardened.** `harden_system_prompt()` is applied at the two application chokepoints (`flows/services.call_llm`, `subagents/base`). HyperGate is deliberately excluded — documented at its call site.
- **Western-only runs are enforced at one choke point.** `RunPipelineCommandHandler.handle`, `main()` and `headless.ask()` set `core/model_policy.restrict_blocs()` from the preset id. `registry.build_provider()`, `direct.build_fallback_provider()` and `image_generation._resolve_model_config()` refuse any other bloc. Never build a provider around these: the restriction would silently not apply. Western runs keep their Neuro memory in a separate `-western` store, embedded by OpenAI only.
- **Model- or web-authored text is wrapped**, never interpolated raw — use `build_web_sources_block()` / `_wrap_external_content()`. Never persist caller-supplied `previous_synthesis` to memory as system output.

---

## 6. Working with Neuro & Compression

- **Recall:** `neuro.server.create_neuro_router()` → `/neuro/recall` — auto-called in pipeline run.
- **Learn:** `/neuro/learn` saves final synthesis at pipeline end.
- **Compression:** `neuro.compression.smart_compress(text, ext, level)` — `Aggressive` keeps only signatures; `Minimal` does general cleanup.
- **L1/L2:** L1=bundle files, L2=append-only JSONL index, both searched by embedding. There is no L3: recall does not search archived sessions (removed in audit 3, L-1; archived summaries were empty and carried no provenance).
- **Tenant isolation:** Use `agent_id` in Neuro requests → `~/.neuro/agents/<id>`.

---

## 7. Cross-Cutting Concerns

### Security (Defense in Depth)
- **Input:** `sanitization.sanitize_for_prompt()` — XSS stripping, null-byte removal, prompt-injection regex matched against an NFKC + casefold copy of the text (the original is kept, so CJK and typographic input is not rewritten)
- **Auth:** Token-based with scoped permissions (`auth.py`)
- **Rate limiting:** Token-bucket per client IP (`rate_limiter.py`)
- **CSRF:** HMAC-SHA256 signed tokens in Next.js API routes and FastAPI `require_csrf`
- **Circuit breaker:** Automatic provider fallback (`circuit_breaker.py`)
- **Headers:** X-Frame-Options, X-Content-Type-Options, Referrer-Policy, HSTS, CSP

### Self-Healing CI/CD

`.github/workflows/self-healing-ci.yml` — healing-profile → loop1-static → loop2-runtime → loop3-evolutionary → healing-verification, nightly/manual only. The PR-enforced coverage gate is `coverage.yml`: 60% fail, 80% warn (69% measured 2026-09-29). The nightly workflow keeps its own 30% floor because it measures a different suite.

### Ratchets

Every count below must match exactly: a ratchet fails when the number rises and when it falls without the limit following. The workflows hold the live limits; these are the values after the audit 8 follow-ups (2026-12-03), with Ruff lowered by method audit 4, packages A and B, and by the rate-limiter factory fix (2026-12-17), Silent failures by its section 8 review (2026-12-15), Silent failures and Bandit by the Sentry 3 fix (2026-12-17), Ruff and Silent failures by the search failure contract (2026-12-23), Ruff by the citation rule moving to `domain/citation_url.py` (2026-12-31), by the withdrawn-model cleanup and by the new preset line-ups (both 2027-01-01), and Vulture by the Neuro audit (2026-12-24) and the 2026-12-31 bug hunt.

| Gate | Limit | Where |
|------|-------|-------|
| Import-linter contract 1 (layers) | 24 | `pr-architecture.yml`, `scripts/count_importlinter_exceptions.py --contract 1` |
| Import-linter contract 2 (`application -> infrastructure`) | 45 | same, `--contract 2` |
| Ruff | 1486 | `test.yml`, `scripts/ruff_ratchet.py` |
| mypy | 423 | `test.yml`, `scripts/mypy_ratchet.py` |
| Silent failures | 71 | `test.yml`, `scripts/silent_failure_ratchet.py` |
| Vulture | 246 | `test.yml`, `scripts/vulture_ratchet.py` |
| Bandit | 81 | `security.yml`, `scripts/bandit_ratchet.py` |
| Coverage | 60% fail, 80% warn; packages domain 92, core 85, application 80, api 78, infrastructure 72 | `coverage.yml` |

---

## 8. Workflow Orchestration

1. **Plan First** — Enter plan mode for any non-trivial task (3+ steps or architectural decisions).
2. **Subagent Strategy** — Use subagents liberally to keep main context clean. Offload research and parallel analysis.
3. **Verification Before Done** — Never mark a task complete without proving it works (tests, logs, diffs).
4. **Autonomous Bug Fixing** — When given a bug report, just fix it. Point at logs, errors, failing tests — then resolve them.

---

## 9. Core Principles

- **Simplicity First** — Make every change as simple as possible. Impact minimal code.
- **Root Causes** — No temporary fixes. Senior developer standards.
- **Minimal Impact** — Changes should only touch what's necessary.
- **Architectural & Paradigm Integrity** — Every addition, change, fix, and enhancement suggested and implemented by an agent MUST strictly follow the project's established architecture and use the optimal programming paradigms and design patterns for each specific module.

---

## 10. Living Documentation

| Doc | How it updates |
|-----|---------------|
| `ARCHITECTURE_MINDMAP.md`, `docs/CODEBASE_MINDMAP.md`, the `gen:` markers in this file, `ui-next/src/lib/capabilities.generated.ts` | `python scripts/update_mindmap_meta.py` patches the date and counts. `.githooks/post-commit` runs it after each commit, but only once a clone has run `git config core.hooksPath .githooks` (CONTRIBUTING.md); a fresh clone has no hooks. Either way, `generated-docs-drift` in `pr-architecture.yml` fails a PR whose counts are stale |
| `graphify-out/` | Not in the repo and not built by any hook. Run `/graphify` to create it |
| `.claude/skills/map-*/SKILL.md` | `scripts/check_skill_maps.py` reports which map a new or deleted file made stale; `.githooks/pre-commit` runs it as a warning when hooks are on. Run `/update-maps` to rewrite the affected map, then `--update` to re-baseline |
| `AGENTS.md` | Manual — update when adding methods, presets, or major architectural changes |

*For complete architectural analysis see `ARCHITECTURE_MINDMAP.md`. For a dependency graph, run `/graphify`; it writes `graphify-out/GRAPH_REPORT.md`.*

<!-- studio-pipeline -->
# Studio operating rules (adopted design pipeline)

## Scope — read this before invoking any stage

Reasoner is an **application**, not a client marketing site. Only four stages apply:
`/adopt` → `/art-direction` → `/build` → `/qa-gate`.

`/positioning`, `/copy`, `/architecture`, `/intake` and `/growth` presuppose a buyer, a
funnel and an SEO surface. They are installed but **do not run them here** — they will
produce fiction against this repo.

The surface under this pipeline is **`ui-next/` only**. `src/reasoner/**` is the Python
backend and is out of scope for every stage; the write gate is scoped so arming it can
never block backend work.

## Artifacts
`spec/brief.md` → `spec/art-direction.md` + `ui-next/src/styles/tokens.css`
→ `spec/ia.md` → source → `spec/qa-report.md`

Written: `spec/art-direction.md`, `spec/banlist.md`, `spec/qa-report.md` (audit 8 WS9-8).
Still stubs that say "Not written yet": `spec/brief.md` and `spec/ia.md`. The other stubs
(`growth-plan.md`, `message-map.md`, `query-map.md`) belong to stages that do not run here.

## Hard rules
- Never invent a fact. Metrics, benchmarks, model claims, dates: if it is not verifiable
  in this repo, write `[INPUT REQUIRED: <question>]`.
- Never introduce a raw colour, font-size, spacing or radius value in `ui-next/src/**`
  component code. Every value comes from `ui-next/src/styles/tokens.css`.
- Tailwind v4 declares the theme CSS-natively in `ui-next/src/app/globals.css`. Do not
  create `tailwind.config.ts`. Reconcile tokens against globals.css; do not duplicate it.
- Never write into `ui-next/src/` before `spec/art-direction.md` and
  `ui-next/src/styles/tokens.css` exist and are non-empty. A hook blocks this; do not
  work around it. The hook is inert until `spec/.gate-enabled` exists.
- `spec/banlist.md` is binding on every visual decision.
- Label non-obvious claims VERIFIED / INFERENCE / HYPOTHESIS / UNKNOWN.
- If a required input is missing, stop and ask. Do not proceed on assumption.

## Quality floor (never announced, never negotiable)
Responsive from 320px. Visible keyboard focus. `prefers-reduced-motion` respected.
Semantic landmarks. Real alt text. WCAG 2.2 AA.

## Budgets (see .github/workflows/quality.yml, currently advisory)
LCP <= 2.0s and CLS <= 0.05 lab; field targets LCP <= 2.5s / INP <= 200ms / CLS <= 0.1 at p75.
Max 2 text families (display + body) plus 1 monospace for code and data, 4 weights,
self-hosted woff2. Only the text families preload; the mono loads below the fold. This
matches `spec/art-direction.md` §4 and `ui-next/src/app/fonts.ts`: League Spartan 700
(display), Figtree 400/600 (text), Inconsolata (mono).

## Hook wiring is not in git

The three studio hooks (`SessionStart` session-context, `PreToolUse` stage-guard,
`PostToolUse` token-guard) are not wired. Their scripts in `.claude/hooks/` are tracked,
but `.claude/settings.json` is gitignored and has no hooks in it, and the tracked
`.claude/settings.local.json` wires only the impeccable skill's hooks. Until someone adds
the three entries, the gate described above does not run, in this checkout or a fresh one.

## Adopted project
This project existed before the pipeline. Run `/adopt` once to populate `spec/`.
Local dev is `npm --prefix ui-next run dev` on http://localhost:3000 — always the dev
server, never a production build (the prod build's SSRF guard blocks the localhost backend).
