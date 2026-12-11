<!-- AGENTS.md -- Reasoner v2.1.0 -->

> This file is written for AI coding agents. It assumes you know nothing about this project.
> Read this first before making any changes.

---

## 1. Project Overview

**Reasoner** is a production-grade AI reasoning orchestrator written in Python with a Next.js frontend. It decomposes complex problems into structured multi-phase pipelines, leverages multiple LLMs from diverse training ecosystems in parallel, applies independent critique, stress-tests solutions, and synthesizes actionable recommendations with epistemic labeling.

- **Version:** 2.1.0 (single source of truth: `__version__` in `src/reasoner/__init__.py`)
- **Python:** 3.12+
- **License:** Business Source License 1.1 (`LICENSE`)

### What This Project Is NOT

It is not a chatbot. It is a **reasoning orchestrator** that treats reasoning as a first-class engineering problem: classify -> decompose -> vet context -> generate (parallel, cross-lab) -> critique -> stress-test -> synthesize -> epistemic label -> action blueprint.

---

## 2. Technology Stack

### Backend
| Layer | Technology |
|-------|------------|
| Runtime | Python 3.12+ (versions of every package: `requirements.txt`) |
| Web Framework | FastAPI with uvicorn |
| Data Validation | Pydantic v2 |
| HTTP Client | httpx |
| LLM Routing | OpenRouter (primary); direct adapters for Anthropic, OpenAI, Google, Mistral, DeepSeek, xAI, Perplexity and Qwen. Kimi, GLM and MiniMax route through OpenRouter; Ollama runs locally |
| Search | Perplexity Sonar, Brave Search API, Tavily |
| Database | PostgreSQL (asyncpg), SQLite (aiosqlite), SQLAlchemy 2 async ORM, Alembic migrations |
| Cache / Sessions | Redis (quota caching, rate limiting, session store) |
| Auth | Supabase JWT + local JWT fallback, token-based scoped auth |
| Billing | Stripe (checkout, webhooks, pro/enterprise tiers), PayPal webhooks |
| File Processing | pypdf, python-docx, python-magic |
| Web Scraping | lxml |
| Financial Data | yahooquery |
| Math | AST whitelist evaluator (`widgets/calculator.py`) |
| Memory/Cache | Custom token cache, Neuro-based long-term memory with embedding search |
| Security | Custom auth manager, token-bucket rate limiter, circuit breaker, input sanitization, prompt-injection filtering, CSRF HMAC-SHA256 |
| Production WSGI | gunicorn with uvicorn workers |
| Monitoring | psutil (memory limits), Sentry tracing |

### Frontend (`ui-next/`)
| Layer | Technology |
|-------|------------|
| Framework | Next.js 16 (App Router; exact versions: `ui-next/package.json`) |
| UI Library | React 19 |
| Language | TypeScript 5 |
| Styling | Tailwind CSS v4 |
| State | Zustand v5 (client), SWR v2 (server) |
| Persistence | IndexedDB via `idb` v8 |
| Markdown | react-markdown, react-syntax-highlighter, remark-gfm, rehype-highlight |
| Icons | lucide-react |
| Animation | framer-motion |
| Auth | `@supabase/supabase-js`, `@supabase/ssr` |
| Error Tracking | `@sentry/nextjs` |
| Testing | Vitest v4, @testing-library/react, @playwright/test |
| Linting | ESLint 9 flat config (`eslint.config.mjs`) |

**Critical frontend note:** Tailwind CSS v4 does **NOT** use a `tailwind.config.ts` file. Configuration is CSS-native via `@import "tailwindcss"` in `globals.css` and the `@tailwindcss/postcss` PostCSS plugin. However, a legacy `tailwind.config.js` (v3-style) still exists in `ui-next/` for backward compatibility -- do not delete it without verifying nothing depends on it, but prefer CSS-native configuration for new work.

---

## 3. Project Structure

Not duplicated here, so it cannot drift. For where things live, use the
folder-to-skill table in `CLAUDE.md` §3.1 and load the matching `map-*` skill
under `.claude/skills/`. `CLAUDE.md` §3.2 has the top-level tree and
`ARCHITECTURE_MINDMAP.md` the full architecture map.

---

## 4. Build, Test, and Development Commands

### Backend
```bash
# Install dependencies
pip install -r requirements.txt

# Run CLI
python main.py --list-presets
python main.py --list-models
python main.py --problem "..." --preset <id> [--top-k N] [--sequential] [--source-type <type>]
python main.py --resume state.json

# Start API server (development)
uvicorn asgi:app --reload --port 8003

# Run tests (the fast suite; never the billed slow/integration lane by accident)
python -m pytest tests/ -m "not slow and not integration" -n 4 --dist loadscope

# With coverage
python -m pytest tests/ -m "not slow and not integration" --cov=src/reasoner --cov-report=html

# The slow/integration lane makes real, billed OpenRouter calls. Run it on
# purpose, through the integration-live workflow (see CLAUDE.md section 4).

# Python linting & formatting (Ruff config lives in pyproject.toml)
ruff check src/reasoner/
ruff format src/reasoner/

# Database migrations
alembic upgrade head
alembic revision --autogenerate -m "description"
```

### Frontend
```bash
cd ui-next
npm install
npm run dev          # Development server (http://localhost:3000)
npm run build        # Production build (standalone output)
npm run start        # Start production server
npm run lint         # ESLint (flat config)
npm run test         # Vitest unit tests
npm run test:watch   # Vitest watch mode
npm run test:e2e     # Playwright E2E tests
npm run test:e2e:ui  # Playwright E2E tests with UI
```

### Full Stack (Local)
```bash
# One-command start (backend + frontend)
python start_all.py

# Or individually:
uvicorn asgi:app --reload --port 8003
cd ui-next && npm run dev

# Full production stack (Caddy, backend, frontend, Postgres, Redis)
docker compose up -d
```


---

## 5. Code Style & Naming Conventions

### Python
- **Indentation:** 4 spaces
- **Functions/variables/modules:** `snake_case`
- **Dataclasses, enums, test classes:** `PascalCase`
- **Type hints:** Prefer type hints when intent is unclear; use `from __future__ import annotations` at the top of files when using modern typing
- **Docstrings:** Use triple-double-quote docstrings for modules and public functions
- **Imports:** Group stdlib, third-party, and local imports separately
- **Linter config:** Ruff and mypy settings live in `pyproject.toml`; pytest options live in `pytest.ini`. `.pre-commit-config.yaml` exists for the `pre-commit` tool, but the enforced hooks are in `.githooks/` (`git config core.hooksPath .githooks`).
- **Logging safety:** secrets are redacted from every log record by `install_global_redaction()` in `logging_utils.py`, which `reasoner/__init__.py` installs at import. Do not add a logger filter for this: a filter on the root logger never runs for records from named child loggers.

### TypeScript / Frontend
- **Components:** PascalCase files, default export for page components
- **Hooks:** `useCamelCase`
- **Styling:** Tailwind CSS v4 utility classes
- **UI blocks:** Document new helper UI blocks in the same file rather than scattering markup elsewhere
- **ESLint:** Uses ESLint 9 flat config (`eslint.config.mjs`) extending `eslint-config-next/core-web-vitals` and `eslint-config-next/typescript`
- **Testing:** Co-locate `.test.ts` files next to the source files they test (e.g., `src/hooks/useX.test.ts`, `src/lib/utils.test.ts`)
- **Path aliases:** Use `@/` prefix mapped to `./src/*` (configured in `tsconfig.json` and `vitest.config.ts`)

---

## 6. Testing Strategy

### Backend
- **Framework:** pytest with pytest-asyncio, pytest-timeout, pytest-xdist
- **Location:** `tests/` directory at repo root
- **Naming:** `test_*.py` files, `Test...` classes
- **Configuration:** `pytest.ini` sets `testpaths = tests` and `pythonpath = src`
- **Parallel execution:** `pytest.ini` sets no `-n`. Pass `-n 4 --dist loadscope` (or `-n auto`) yourself; keep `--dist loadscope` beside every `-n` (requires `pytest-xdist`)
- **Markers:**
  - `slow` -- billed, real-call tests; deselect with `-m "not slow"`
  - `integration` -- integration tests
  - `timeout` -- tests with timeout threshold (requires pytest-timeout)
- **Async config:** `asyncio_mode = auto` and `asyncio_default_fixture_loop_scope = session` in `pytest.ini`. All async fixtures share a single event loop for the entire test session because the project uses in-memory singletons (rate limiter, circuit breaker, auth store) that persist across tests.
- **Fixtures:** Defined in `tests/conftest.py`:
  - `sample_pipeline_state`, `sample_llm_messages`, `sample_llm_config`, `mock_llm_response`
  - `sample_widget_params`, `sample_domain_events`
  - `run_state_store`
  - `event_loop_policy` (Windows-compatible selector event loop)
  - `writable_temp_dirs` (session-scoped autouse)
  - `clear_token_cache` (async autouse to prevent stale cache hits)
- **Test environment:** `CSRF_ENFORCE_BACKEND` is set to `"false"` in `conftest.py` so tests do not need CSRF tokens. `ENVIRONMENT` is set to `"testing"`.
- **Coverage target:** ~70%, minimum gate 60% (enforced in CI)
- **Architecture fitness functions:** Located in `tests/architecture/test_layer_boundaries.py`. Enforces dependency direction (core/domain must not import infrastructure/api), caps file sizes (`api/__init__.py` has a pinned line cap), and checks for circular imports.
- **Guidelines:**
  - Add regression coverage when fixing parsing, routing, or UI rendering bugs
  - Assert on both happy and fallback paths
  - `--durations=10` is enabled by default to show the 10 slowest tests per run

### Frontend
- **Unit tests:** Vitest with jsdom environment, `@testing-library/react`
- **Coverage:** v8 provider, thresholds at 50% lines/functions
- **E2E tests:** Playwright, test directory is `ui-next/e2e/`, base URL `http://localhost:3000`
- **Co-location:** Unit tests live next to source files (`.test.ts`); E2E tests live in `e2e/`

---

## 7. Configuration & Environment

### Required Environment Variables (`.env`)
Copy `.env.example` to `.env` and fill in:

**LLM API Keys**
| Variable | Purpose |
|----------|---------|
| `OPENROUTER_API_KEY` | Primary LLM access (recommended single key for many models) |
| `OPENAI_API_KEY` | Direct OpenAI access (optional) |
| `ANTHROPIC_API_KEY` | Direct Anthropic access (optional) |
| `GOOGLE_API_KEY` | Direct Google Gemini access (optional) |
| `DEEPSEEK_API_KEY` | Direct DeepSeek access (optional) |
| `MISTRAL_API_KEY` | Direct Mistral access (optional) |
| `XAI_API_KEY` | Direct xAI Grok access (optional) |
| `PERPLEXITY_API_KEY` | Perplexity Sonar access (optional) |
| `DASHSCOPE_API_KEY` | Alibaba Qwen access (optional) |
| `MOONSHOT_API_KEY` | Moonshot Kimi access (optional) |
| `ZHIPUAI_API_KEY` | ZhipuAI GLM access (optional) |
| `NVIDIA_API_KEY` | NVIDIA API access (optional) |

**Security & Admin**
| Variable | Purpose |
|----------|---------|
| `ADMIN_API_KEY` | Required for production admin endpoints; generate with `secrets.token_urlsafe(32)` |
| `CSRF_SECRET` | HMAC-SHA256 signing secret; generate with `secrets.token_urlsafe(32)` |
| `ENVIRONMENT` | `development` or `production`; omitting defaults CORS to dev mode (insecure) |

**Server & Networking**
| Variable | Purpose |
|----------|---------|
| `DEBUG` | Must be `false` in production |
| `LOG_LEVEL` | DEBUG, INFO, WARNING, ERROR, CRITICAL |
| `SERVER_HOST` / `SERVER_PORT` | FastAPI bind address (default 127.0.0.1:8003) |
| `UVICORN_HOST` | Uvicorn bind host (default 127.0.0.1; use 0.0.0.0 in containers) |
| `CORS_ORIGINS` | Comma-separated allowed frontend origins |
| `REASONER_API_URL` | Frontend proxy target (default http://localhost:8003) |
| `TRUSTED_PROXIES` | Comma-separated IPs for X-Forwarded-For parsing (optional) |
| `OPENROUTER_HTTP_REFERER` | OpenRouter analytics header for rank tracking (optional) |
| `OPENROUTER_APP_TITLE` | OpenRouter analytics header for rank tracking (optional) |

**Rate Limiting & Resilience**
| Variable | Purpose |
|----------|---------|
| `RATE_LIMIT_PER_MINUTE` / `RATE_LIMIT_PER_HOUR` / `RATE_LIMIT_BURST` | Token-bucket config |
| `RATE_LIMITER_MODE` | `memory` (default, unsafe for multi-worker) or `redis` |
| `CIRCUIT_BREAKER_MODE` | `memory` (default, unsafe for multi-worker) or `redis` |
| `MEMORY_LIMIT_MB` / `MEMORY_WARNING_MB` | Process memory limits |
| `REQUEST_TIMEOUT_SECONDS` | Request timeout (default 300) |

**Search & Documents**
| Variable | Purpose |
|----------|---------|
| `BRAVE_SEARCH_API_KEY` | Brave Search API key (web, image and video search) |
| `TAVILY_API_KEY` | Tavily search API key (optional) |
| `COHERE_RERANK_ENABLED` | Enable Cohere reranking via OpenRouter |
| `COHERE_RERANK_MODEL` | Rerank model ID (default: cohere/rerank-4-fast) |
| `DOCUMENT_SEMANTIC_RETRIEVAL_ENABLED` | Opt-in semantic chunking for uploaded files |
| `DOCUMENT_CHUNK_SIZE` / `DOCUMENT_CHUNK_OVERLAP` / `DOCUMENT_INDEX_MAX_CHARS` | Chunking params; characters indexed per document |

**SaaS Auth**
| Variable | Purpose |
|----------|---------|
| `SUPABASE_URL` / `SUPABASE_ANON_KEY` / `SUPABASE_SERVICE_ROLE_KEY` | Supabase project credentials |
| `JWT_SECRET_KEY` | Local dev JWT fallback when Supabase is unavailable |
| `ALLOW_ANONYMOUS_RUNS` | Set `true` to allow account-less runs (fallback: legacy `ENABLE_LEGACY_API_KEY`) |

**Database & Cache**
| Variable | Purpose |
|----------|---------|
| `DATABASE_URL` | PostgreSQL connection string (default with asyncpg driver) |
| `POSTGRES_PASSWORD` | Standalone Postgres password |
| `DB_POOL_SIZE` | Asyncpg connection pool size (default 10) |
| `REDIS_URL` | Redis connection string (default redis://localhost:6379/0) |

**Stripe Billing**
| Variable | Purpose |
|----------|---------|
| `STRIPE_SECRET_KEY` / `STRIPE_WEBHOOK_SECRET` | Stripe API and webhook secrets |
| `STRIPE_PRO_PRICE_ID` / `STRIPE_ENTERPRISE_PRICE_ID` | Product price IDs |
| `APP_URL` | Frontend URL for checkout redirects (default http://localhost:3000) |

**Monitoring**
| Variable | Purpose |
|----------|---------|
| `SENTRY_TRACES_SAMPLE_RATE` | Sentry tracing sample rate (0.0 = no traces, 1.0 = all traces, default 0.1) |

**Git Integration (Optional)**
| Variable | Purpose |
|----------|---------|
| `ORCHESTRATOR_GIT_ENABLED` | Enable Git integration |
| `ORCHESTRATOR_GIT_STRATEGY` | `manual`, `after_each_task`, `after_phase`, or `after_project` |
| `ORCHESTRATOR_GIT_AUTO_PUSH` | Auto-push to remote (use with caution) |

**Feature Flags**
| Variable | Purpose |
|----------|---------|

**NEVER commit `.env` with real values.**

---

## 8. Security Considerations

- **Input Sanitization:** All user inputs pass through `reasoner.sanitization.sanitize_for_prompt()` before reaching LLM prompts
- **Prompt Injection Defense:** Layered filtering in sanitization module
- **XSS Prevention:** Regex-based `<script>` stripping, HTML tag removal, NFKC normalization in `RunRequest.validate_problem()`
- **Rate Limiting:** Token-bucket rate limiter per client IP (`rate_limiter.py`); Redis backend available for multi-worker deployments
- **Authentication:** Token-based auth with scoped permissions (`auth.py`); Supabase JWT primary, local JWT fallback
- **Circuit Breaker:** Automatic fallback when providers fail (`circuit_breaker.py`)
- **CSRF Protection:** CSRF token endpoints for state-changing operations (HMAC-SHA256 signed, verified in Next.js API routes **and** FastAPI backend via `require_csrf`)
- **Security Headers:** X-Frame-Options, X-Content-Type-Options, Referrer-Policy, HSTS (production), dynamic CSP with WebSocket origin allowlist
- **CORS:** Restricted to known origins (configurable via `CORS_ORIGINS` env var) with an explicit header whitelist
- **Frontend proxy validation:** Next.js API routes validate upstream URLs against port allowlists and block private IPs in production
- **Admin endpoint hardening:** Admin endpoints require BOTH a valid JWT with `admin` scope AND a correct `X-Admin-Key` header; uses `secrets.compare_digest()` for constant-time comparison
- **Environment guard:** `ENVIRONMENT=development` explicitly logs an insecure-CORS warning on startup
- **Safe logging:** `install_global_redaction()` (called from `reasoner/__init__.py`) redacts API keys and secrets from all log output
- **Horizontal Scaling Limitations:** Rate limiter and circuit breaker are in-memory by default. For multi-worker deployments, set `RATE_LIMITER_MODE=redis` / `CIRCUIT_BREAKER_MODE=redis`, and place a shared rate limiter (e.g., Redis or reverse-proxy) in front of the app.

---

## 9. Architecture Patterns

1. **Event Sourcing (partial)** -- Domain events and EventBus are operational for observability (logging, metrics, Langfuse). Full event-sourced state management targeted for v3.0.
2. **CQRS (partial)** -- Commands and queries are defined as message types in `application/commands/` and `application/queries/`. CQRS handlers exist in `application/handlers/` and are available for async/distributed use cases. The hot path (SSE/CLI) uses `PipelineOrchestrator` directly to avoid indirection.
3. **Hexagonal Architecture** -- Domain depends on protocols (Widget, Phase, LLMPort), not concrete implementations. Port interfaces in `core/ports/` are implemented by adapters in `infrastructure/`.
4. **WorkflowStrategy Composition** -- Method-specific behaviors composed via 20 WorkflowStrategy implementations in `application/flows/`. WorkflowRunner handles phase lifecycle (retry, timeout, quality, event publishing).
5. **Provider Router with Fallbacks** -- Cross-lab diversity with automatic fallback on failure; `_MODEL_WHITELIST` maps supported model IDs
6. **HyperGate Pre-Routing** -- 6 parallel sub-agents detect language, complexity, directness, web need, and optimal method
7. **Token Optimization** -- Phase-specific budgets (`PHASE_TOKEN_BUDGETS`), context compression (`ContextCompressor`), token-aware caching
8. **Security in Depth** -- Input sanitization, prompt injection filtering, rate limiting, scoped auth, CSRF protection, XSS prevention
9. **Dual-Stream Frontend** -- SSE carries all phase data/events; WebSocket is used ONLY for control signals (stop, status) to avoid double-processing
10. **SaaS-Ready** -- Supabase auth, Stripe + PayPal billing, Redis caching, PostgreSQL persistence, quota enforcement, tiered presets

---

## 10. Working with Neuro & Compression

- **Recall (Bootstrap):** `neuro.server.create_neuro_router()` provides the `Recall` endpoint. Automatically called in `ReasonerPipeline.run` to fetch relevant context from long-term memory.
- **Learn (Ingest):** The `Learn` endpoint is called at the end of the pipeline to save the final synthesis. Tag entries with metadata (e.g., `preset`, `task_type`).
- **Compression:** Use `neuro.compression.smart_compress(text, ext, level)` to reduce token usage. Modes:
  - `Aggressive` -- structural analysis, keeps only signatures
  - `Minimal` -- general cleanup
- **Tenant Isolation:** Use `agent_id` in Neuro requests to ensure data is stored in separate directories (`~/.neuro/agents/<id>`).

---

## 11. Reasoning Methods

The pipeline supports multiple reasoning methodologies. Each method has its own phase module and renderer:

**Core Methods**
1. **Multi-Perspective** -- Parallel constructive/destructive/systemic/minimalist analysis
2. **Debate** -- Adversarial reasoning with opening, rebuttal, judge phases
3. **Jury** -- Expert panel with generator, critic, verifier roles
4. **Research** -- Up to 3 rounds of planned web searches, then a cited answer (the Prism loop, `PRISM_RESEARCHER_ENABLED`, is off by default)
5. **Scientific** -- Hypothesis generation and falsification
6. **Socratic** -- Deep questioning through dialectic
7. **Pre-Mortem** -- Risk analysis via future failure simulation
8. **Bayesian** -- Belief updating with probabilistic reasoning
9. **Dialectical** -- Thesis-antithesis-synthesis
10. **Analogical** -- Cross-domain analogy mapping
11. **Delphi** -- Expert panel consensus (structured)
12. **CoVE** -- Chain-of-Verification
13. **SoT** -- Skeleton-of-Thought
14. **ToT** -- Tree-of-Thoughts
15. **PoT** -- Program-of-Thoughts
16. **Self-Discover** -- Dynamic reasoning module composition
17. **Writing** -- Cited article: sources, a model fact-check with one rewrite, link check
18. **Article** -- Augmented long-form pipeline with parallel pre-research
19. **Brainstorming** -- Divergent idea generation
20. **Coding** -- Generates code and tests; runs neither
21. **Iterative Critique** -- Generator-critic refinement loops with convergence guards

Questions that are not in English are translated for every method (`LANGUAGE_PIVOT_ENABLED`, except `NATIVE_LANGUAGE_METHODS`); the Cross-Language, Subagent and Image-Gen methods were removed on 2026-12-11 (`domain/preset_core.RETIRED_METHODS`).

**Vertical Solution (VS) Phases**
- `vs_behavioral_audit.py`, `vs_calibration.py`, `vs_claim_extraction.py`, `vs_conflict_surfacing.py`, `vs_coverage_audit.py`, `vs_decomposition.py`, `vs_generation.py`, `vs_probe_generation.py`, `vs_verification_routing.py`

---

## 12. Presets & Model Routing

The registry defines a Budget and a Premium tier per method, plus a few extra tiers such as the experimental `multi-perspective-ultra-budget` (live counts: the `gen:` markers in `CLAUDE.md`). Each base preset also has a Western-only twin (`<method>-western-<tier>`, US/EU models only), generated by `scripts/gen_western_presets.py`. Presets define which models are used for each phase role. The UI orders methods and their presets from most cost-effective to least and defaults to the first method/preset.

- **Budget** -- Cheapest models, fastest
- **Premium** -- Best available models

Key commands:
```bash
python main.py --list-presets      # Show all presets + key status
python main.py --list-models       # Show all model IDs grouped by ecosystem
```

---

## 13. CI/CD

- **File:** `.github/workflows/self-healing-ci.yml`
- **Triggers:** Push to `main`/`develop`, PRs to `main`, nightly cron (2 AM), manual dispatch
- **Jobs:**
  - `healing-profile` -- baseline coverage, doc gaps, monitoring gaps
  - `loop1-static-healing` -- introspection engine + test generation + coverage gating (60% fail, 80% warn)
  - `loop2-runtime-healing` -- circuit breaker + health checks + smoke tests
  - `loop3-evolutionary-healing` -- failure patterns, spec drift, optimization proposals
    - `healing-verification` -- artifact verification, healing summary generation
- **Artifacts:** introspection reports, generated tests, coverage reports, evolutionary reports, healing summaries (retention 7--90 days)

---

## 14. Commit & Pull Request Guidelines

- Follow short, imperative subjects with Conventional prefixes (`feat:`, `fix:`, `docs:`, etc.)
- Describe UI changes (screenshots if layout shifts) and note commands you ran
- When the feature touches presets, methods, or docs, mention CRITICAL API keys or `.env` expectations in the PR
- Update `README.md`, `CLAUDE.md`, and `QWEN.md` whenever new stages, methods, or UI affordances ship

---

## 15. Workflow Orchestration (Agent Guidelines)

### Plan Mode Default
- Enter plan mode for ANY non-trivial task (3+ steps or architectural decisions)
- If something goes sideways, STOP and re-plan immediately
- Use plan mode for verification steps, not just building
- Write detailed specs upfront to reduce ambiguity

### Subagent Strategy
- Use subagents liberally to keep main context window clean
- Offload research, exploration, and parallel analysis to subagents
- One task per subagent for focused execution

### Self-Improvement Loop
- After ANY correction from the user: update `tasks/lessons.md` with the pattern
- Write rules for yourself that prevent the same mistake
- Review lessons at session start for relevant project

### Verification Before Done
- Never mark a task complete without proving it works
- Run tests, check logs, demonstrate correctness
- Ask yourself: "Would a staff engineer approve this?"

### Demand Elegance (Balanced)
- For non-trivial changes: pause and ask "is there a more elegant way?"
- If a fix feels hacky, implement the elegant solution
- Skip this for simple, obvious fixes -- don't over-engineer

### Autonomous Bug Fixing
- When given a bug report: just fix it. Don't ask for hand-holding
- Point at logs, errors, failing tests -- then resolve them

---

## 16. Task Management

1. **Plan First:** Write plan to `tasks/todo.md` with checkable items
2. **Verify Plan:** Check in before starting implementation
3. **Track Progress:** Mark items complete as you go
4. **Explain Changes:** High-level summary at each step
5. **Document Results:** Add review section to `tasks/todo.md`
6. **Capture Lessons:** Update `tasks/lessons.md` after corrections

---

## 17. Core Principles

- **Simplicity First:** Make every change as simple as possible. Impact minimal code.
- **Root Causes:** Find root causes. No temporary fixes. Senior developer standards.
- **Minimal Impact:** Changes should only touch what's necessary. Avoid introducing bugs.
