# Environment Variables

## Core LLM

| Variable | Default | Description |
|---|---|---|
| `OPENROUTER_API_KEY` | — | Primary LLM access key |
| `OPENAI_API_KEY` | — | Direct OpenAI access |
| `ANTHROPIC_API_KEY` | — | Direct Anthropic access |
| `GOOGLE_API_KEY` | — | Google Gemini access |
| `DEEPSEEK_API_KEY` | — | DeepSeek access |
| `MISTRAL_API_KEY` | — | Mistral access |
| `XAI_API_KEY` | — | xAI Grok access |
| `PERPLEXITY_API_KEY` | — | Perplexity Sonar access |
| `DASHSCOPE_API_KEY` | — | Alibaba Qwen access |
| `MOONSHOT_API_KEY` | — | Moonshot Kimi access |
| `ZHIPUAI_API_KEY` | — | ZhipuAI GLM access |

## Jev (HyperGate routing)

TypeSafe's jev, a System One decision model, answers HyperGate's routing
questions (direct? web search? how complex? which method?) in one ~0.5s call.
Uses `OPENROUTER_API_KEY` (OpenRouter's `/api/v1/systemone` endpoint); no
TypeSafe account or key. See `src/reasoner/hypergate/jev_router.py`.

**Any mode but `off` sends each problem's text to TypeSafe via OpenRouter** — a
sub-processor. Log lines carry a hash of the problem, never its text.

| Variable | Default | Description |
|---|---|---|
| `JEV_MODE` | `active` | `active`: jev routes; HyperGate's LLM sub-agents run only when jev fails, times out, or answers below the confidence gate (`JEV_ACCEPT_*` in `core/constants_limits.py`). Each decision is logged as `jev_route {...}`. `shadow`: the LLM sub-agents route and jev is logged beside them as `jev_shadow {...}`. `off`: jev is never called — **the kill switch**. Anything else reads as `off`. Needs `OPENROUTER_API_KEY`; without it jev stays off and startup logs a warning |
| `STAKES_POLICY_MODE` | `off` | High-stakes (health, law, finance) policy, English and Greek regex detection in HyperGate, plus a model detector (`stakes_detector`, a sixth parallel Phase-1 call; it only adds what the regex missed, at confidence >= `STAKES_MODEL_MIN_CONFIDENCE`). `off`: nothing. `shadow`: detect and log `HyperGate stakes ...`, decision unchanged except `stakes` is recorded. `active`: `direct`/`web_search` become a `pipeline` run on a grounded method (`research`, or the classifier's pick if `cove`/`research`). Never changes the user's tier. A method the user named is left alone. Anything else reads as `off`. Also in `active`: VERIFIED in a high-stakes run needs a reviewed PRIMARY authority source (`domain/authority_sources.py`, seed rows unreviewed, so none count until reviewed). Health runs are never saved to Neuro in any mode. Metrics: `reasoner_stakes_detected_total{domain,source}`, `reasoner_stakes_policy_rerouted_total{from_action}`. In `active`, retrieved sources are re-ordered primary-first before synthesis |
| `JEV_MODEL` | `typesafe/jev-1.13` | Pinned model id. The served id is a dated snapshot and is logged per call |

The confidence gate's thresholds are initial values, not measured ones. Tune
them from the `jev_route` lines: `source` says who routed, `reason` why jev was
or wasn't used, and `agree_route` whether jev's declined verdict matched the
LLMs'.

`JEV_MODE` also governs the **iterative-critique critic**
(`application/flows/iterative_critique_phases.py`). In `active`, jev scores each
round's answer on the critic's four dimensions; if every one reaches the
critic prompt's own ACCEPT bar (`ACCEPT_SCORE` in `phases/iterative_critique.py`,
8/10) the round is accepted and the LLM critic is skipped, otherwise the LLM
critic runs as before and writes the flaws the next revision needs. Rounds whose
problem + answer exceed 8000 characters skip jev rather than truncate. Logged
as `jev_ic {...}`; `agree_accept` (shadow mode) says whether jev's accept call
matched the LLM critic's verdict. This sends model-written answers, not just the
user's problem, to TypeSafe.

## Search

| Variable | Default | Description |
|---|---|---|
| `SEARXNG_URL` | `http://localhost:8888` | SearXNG instance URL |
| `SEARXNG_SECRET_KEY` | — | SearXNG secret key |

## Server

| Variable | Default | Description |
|---|---|---|
| `SERVER_HOST` | `127.0.0.1` | FastAPI bind host |
| `SERVER_PORT` | `8000` | FastAPI bind port |
| `UVICORN_HOST` | `127.0.0.1` | Uvicorn bind host |
| `CORS_ORIGINS` | `http://localhost:3000,...` | Comma-separated allowed origins |

## Database

| Variable | Default | Description |
|---|---|---|
| `DATABASE_URL` | — | PostgreSQL connection string |
| `DB_POOL_SIZE` | `8` | Max size of the single shared `asyncpg` pool each worker process holds (`infrastructure/persistence/pg_pool.py`); credits, quota, subscriptions, upload usage, webhooks, user provisioning, advisory locks and the event store all draw from it. Ceiling = workers × (`DB_POOL_SIZE` + 2 for the health probe pool): 8 gunicorn workers × (8 + 2) = 80, under Postgres `max_connections` (default 100, minus superuser-reserved and migration/admin sessions). Raise it only together with `max_connections` or a PgBouncer. Minimum effective value is 2 |
| `EVENT_STORE_DB_PATH` | — (in-package default) | SQLite events.db path — event store + pipeline ownership records. Point this at a mounted volume in production; the installed package dir is replaced on every redeploy |
| `FEEDBACK_DB_PATH` | — (in-package default) | SQLite feedback.db path. Same rationale as `EVENT_STORE_DB_PATH` |

## Rate Limiting & Auth

| Variable | Default | Description |
|---|---|---|
| `RATE_LIMIT_PER_MINUTE` | `60` | Per-minute request limit |
| `RATE_LIMIT_PER_HOUR` | `1000` | Per-hour request limit |
| `RATE_LIMIT_BURST` | `10` | Burst allowance |
| `ADMIN_API_KEY` | — | Admin endpoint key |
| `ADMIN_USER_IDS` | — | Comma-separated user ids whose interactive (JWT) login carries the `admin` scope. Production admin routes need it plus `X-Admin-Key`. API keys can never hold admin. |
| `PRESET_TIER_ENFORCEMENT_ENABLED` | `false` | Return an early HTTP 403 (before credit reservation) when a caller's tier is below the preset's required tier. Premium presets are already refused at runtime either way, as an SSE `PRESET_TIER_REQUIRED` frame after reservation; this flag only changes when and how the refusal surfaces |
| `EMAIL_VERIFICATION_MODE` | `observe` | Gate on the FREE monthly credit grant and API key creation for accounts whose email is not verified. `observe` counts them in `reasoner_unverified_access_total` and allows; `enforce` withholds the grant and refuses key creation with 403 `email_unverified`. See `docs/plans/email-verification-2026-11-12.md` |
| `EMAIL_VERIFICATION_CUTOFF` | — | ISO-8601 UTC time. Accounts created before it skip the gate (grandfathered). Set it in the deploy that switches to `enforce`. A value that does not parse grandfathers nobody and logs an error |

## CSRF & Security

| Variable | Default | Description |
|---|---|---|
| `CSRF_SECRET` | — | HMAC secret for CSRF tokens |
| `CSRF_ENFORCE_BACKEND` | `true` | Require CSRF on state-changing ops |
| `TRUSTED_PROXIES` | — | Comma-separated proxy IPs/CIDRs whose `X-Forwarded-For` is believed. Required when `ENVIRONMENT=production`: startup is refused when empty, because every client behind the proxy would share one rate-limit and anonymous-trial bucket |
| `TRUST_X_REAL_IP` | `false` | Frontend only. `true` lets the Next.js proxy fall back to `X-Real-IP` once `TRUSTED_PROXIES` is set. Set it only when the proxy in front overwrites that header |
| `ALLOW_NO_TRUSTED_PROXIES` | — | `true` lets production start with `TRUSTED_PROXIES` empty. Only for a deployment with no proxy in front |
| `ALLOW_ANONYMOUS_RUNS` | `false` | `true` lets callers run pipelines without an account, capped per client IP. Falls back to the retired `ENABLE_LEGACY_API_KEY` when unset |

## VS (Verbalized Sampling)

| Variable | Default | Description |
|---|---|---|
| `VS_PROBE_GENERATION_ENABLED` | `true` | Enable probe generation stage |
| `VS_DECOMPOSITION_ENABLED` | `true` | Enable VS decomposition stage |
| `VS_COVERAGE_AUDIT_ENABLED` | `true` | Enable coverage audit stage |
| `VS_GENERATION_ENABLED` | `true` | Enable VS generation stage |
| `VS_CALIBRATION_ENABLED` | `true` | Enable calibration stage |
| `VS_CLAIM_EXTRACTION_ENABLED` | `true` | Enable claim extraction stage |
| `VS_VERIFICATION_ROUTING_ENABLED` | `true` | Enable verification routing |
| `VS_CONFLICT_SURFACING_ENABLED` | `true` | Enable conflict surfacing |
| `VS_BEHAVIORAL_AUDIT_ENABLED` | `true` | Enable behavioral audit |

All VS flags are controlled via `VSFeatureFlags` in code; env vars are not yet wired.

## Neuro Memory

| Variable | Default | Description |
|---|---|---|
| `NEURO_REASONING_MODEL` | `openai/gpt-4o-mini` | Model for Neuro recall/learn |
| `NEURO_EMBEDDING_MODEL` | `qwen/qwen3-embedding-8b` | Embedding model for Neuro |

## Other

| Variable | Default | Description |
|---|---|---|
| `COHERE_RERANK_ENABLED` | `true` | Enable Cohere reranking |
| `DOCUMENT_SEMANTIC_RETRIEVAL_ENABLED` | `false` | Semantic retrieval for uploads |
| `UPLOAD_STORAGE_DIR` | — (in-package default) | Upload storage directory. Point this at a mounted volume in production; the installed package dir is replaced on every redeploy |
| `HISTORY_STORAGE_DIR` | — (in-package `history/`) | Run-history directory (one subdirectory per owner). Keep it off the directory that holds the `*.db` files |
| `RUN_CACHE_DIR` | — (in-package `cache/`) | Run-replay cache directory. Mount it in production, or a redeploy drops every cached run |
| `NEURO_DATA_DIR` | — (`~/.neuro`) | Neuro long-term-memory data directory. Mount it in production |
| `DEAD_LETTER_DIR` | — (in-package `logs/`) | Event-bus dead-letter logs, one file per worker. Mount it in production, or a redeploy drops events not yet replayed |
| `SENTRY_TRACES_SAMPLE_RATE` | `0.1` | Sentry sampling rate |
| `DEBUG` | `false` | Debug mode |
| `LOG_LEVEL` | `INFO` | Logging level |
