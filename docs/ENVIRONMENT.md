# Environment Variables

Every variable read under `src/` is listed in the reference table at the bottom. That table is
generated: run `python scripts/gen_environment_doc.py` after adding or removing an
`os.getenv` / `os.environ` read, and add its description to `DOCS` in that script.
`tests/unit/test_environment_doc.py` fails when the table, the code or `.env.example` disagree.

Provider keys: OpenAI, Anthropic, Google, DeepSeek, Mistral, xAI, Perplexity and Alibaba (Qwen) have
direct adapters. Kimi, GLM and MiniMax route through OpenRouter and need only `OPENROUTER_API_KEY`.

## Jev (HyperGate routing)

TypeSafe's jev, a System One decision model, answers HyperGate's routing
questions (direct? web search? how complex? which method?) in one ~0.5s call.
Uses `OPENROUTER_API_KEY` (OpenRouter's `/api/v1/systemone` endpoint); no
TypeSafe account or key. See `src/reasoner/hypergate/jev_router.py`.

**Any mode but `off` sends each problem's text to TypeSafe via OpenRouter** — a
sub-processor. Log lines carry a hash of the problem, never its text.

Variables: `JEV_MODE`, `STAKES_POLICY_MODE`, `JEV_MODEL` (see the reference table below).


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

## Not read under `src/`

Read by the frontend, Docker Compose, Caddy or CI, so they are not in the generated table.

| Variable | Default | Description |
|---|---|---|
| `TRUST_X_REAL_IP` | `false` | Frontend only. `true` lets the Next.js proxy fall back to `X-Real-IP` once `TRUSTED_PROXIES` is set. Set it only when the proxy in front overwrites that header |
| `NEXT_PUBLIC_ENABLED_OAUTH_PROVIDERS` | — | Frontend: OAuth providers shown on the sign-in page |
| `REASONER_API_URL` | — | Frontend: backend base URL the Next.js proxy calls |
| `SUPABASE_ANON_KEY` | — | Supabase anon key, passed to the frontend by `docker-compose.yml` |
| `POSTGRES_PASSWORD` | — | Password for the Postgres container in `docker-compose.yml` |
| `DOMAIN` | — | Public host name for the Caddy deployment (`Caddyfile.prod`) |
| `ACME_EMAIL` | — | Email for Caddy's ACME certificate registration |

Verbalized Sampling stage flags are set in code (`VSFeatureFlags`, `core/vs_constants.py`); no env vars are wired.

## Reference (generated)

<!-- gen:env -->
| Variable | Default | Read in | Description |
|---|---|---|---|
| `ACR_BENCHMARKS_ENABLED` | `false` | `core/settings.py` | Run ACR capability benchmarks. |
| `ACR_BENCHMARK_WARMUP_CALLS` | `50` | `core/settings.py` | Calls made per model before ACR benchmark scores count. |
| `ACR_ENABLED` | `false` | `core/settings.py` | Enable the Adaptive Capability Router (ACR). |
| `ACR_EXPLORATION_RATE_BUDGET` | `0.15` | `core/settings.py` | ACR exploration rate on the Budget tier. |
| `ACR_EXPLORATION_RATE_PREMIUM` | `0.05` | `core/settings.py` | ACR exploration rate on the Premium tier. |
| `ACR_LEARNING_ENABLED` | `false` | `core/settings.py` | Let ACR update its capability estimates from run outcomes. |
| `ACR_MODE` | `shadow` | `core/settings.py` | ACR operating mode: `shadow`, `advisory` or `adaptive`. |
| `ACR_POSTERIOR_DB_PATH` | — | `core/settings.py` | SQLite file holding the ACR online learner posteriors, shared by the workers of one host. Empty means `~/.reasoner/acr/posteriors.db`. Read only when `ACR_ENABLED` and `ACR_LEARNING_ENABLED` are both true. |
| `ADMIN_API_KEY` | — | `core/settings.py` | Admin endpoint key |
| `ADMIN_USER_IDS` | — | `core/settings.py` | Comma-separated user ids whose interactive (JWT) login carries the `admin` scope. Production admin routes need it plus `X-Admin-Key`. API keys can never hold admin. |
| `ALLOW_ANONYMOUS_RUNS` | (computed in code) | `core/settings.py` | `true` lets callers run pipelines without an account, capped per client IP. Falls back to the retired `ENABLE_LEGACY_API_KEY` when unset |
| `ALLOW_NO_TRUSTED_PROXIES` | — | `core/settings.py` | `true` lets production start with `TRUSTED_PROXIES` empty. Only for a deployment with no proxy in front |
| `ANONYMOUS_DAILY_CREDIT_CAP` | `50` | `core/settings.py` | Daily credit cap per anonymous client when `ALLOW_ANONYMOUS_RUNS` is on. |
| `ANONYMOUS_TIER` | `free` | `core/settings.py` | Tier that anonymous callers run as. Production refuses any value but `free` at startup; an unknown value falls back to `free`. |
| `ANTHROPIC_API_KEY` | — | `core/settings.py` | Direct Anthropic access |
| `APP_URL` | `http://localhost:3000` | `core/settings.py` | Public URL of the web app (used in links the backend emits). |
| `ARTICLE_USE_ADAPTERS` | `0` | `application/flows/article.py` | `1` routes the article flow through adapters. |
| `AUGMENTATION_CACHE_ENABLED` | `true` | `core/settings.py` | Cache Article/Writing augmentation results. |
| `AUGMENTATION_CACHE_MAX_ENTRIES` | `128` | `core/settings.py` | Maximum entries in the augmentation cache. |
| `AUGMENTATION_CACHE_TTL_SECONDS` | `86400` | `core/settings.py` | Augmentation cache entry lifetime in seconds. |
| `AUGMENTATION_ENABLED` | `true` | `core/settings.py` | Enable Article/Writing pre-processing (augmentation). |
| `AUGMENTATION_LLM_CONFIRM` | `false` | `core/settings.py` | Confirm augmentation decisions with an LLM call. |
| `BLIND_INDEX_KEY` | — | `security/encryption.py` | Key for searchable (blind-index) hashes of encrypted fields. |
| `BRAVE_SEARCH_API_KEY` | — | `core/settings.py` | Brave Search API key. |
| `BRAVE_SEARCH_ENABLED` | `true` | `core/settings.py` | Enable the Brave Search adapter. |
| `CACHE_SHARE_ANONYMOUS` | `false` | `core/settings.py` | Share the run-replay cache across anonymous callers. |
| `CIRCUIT_BREAKER_MODE` | `redis` | `core/settings.py` | Circuit-breaker state backend: `redis` or in-memory. |
| `CODING_VERBALIZED_SAMPLING` | `true` | `core/settings.py` | Use Verbalized Sampling in the coding method. |
| `COHERE_RERANK_ENABLED` | `true` | `core/settings.py` | Enable Cohere reranking |
| `COHERE_RERANK_MODEL` | `cohere/rerank-4-fast` | `core/settings.py` | Rerank model id (served via OpenRouter). |
| `COMPACTION_ENABLED` | `true` | `core/settings.py` | Compact old events in the event store. |
| `CONTACT_EMAIL` | — | `core/settings.py` | Contact address shown to users. |
| `CORS_ORIGINS` | `http://localhost:3000,http://localhost:8003,http://127.0.0.1:8003,http://localhost:8004,http://127.0.0.1:8004` | `core/settings.py` | Comma-separated allowed origins |
| `CSRF_ENFORCE_BACKEND` | `true` | `core/settings.py` | Require CSRF on state-changing ops |
| `CSRF_SECRET` | — | `core/settings.py`, `start_all.py` | HMAC secret for CSRF tokens |
| `DASHSCOPE_API_KEY` | — | `infrastructure/llm/providers/direct.py` | Alibaba Qwen access |
| `DATABASE_URL` | — | `core/settings.py` | PostgreSQL connection string |
| `DB_POOL_SIZE` | `8` | `core/settings.py` | Max size of the single shared `asyncpg` pool each worker process holds (`infrastructure/persistence/pg_pool.py`); credits, quota, subscriptions, upload usage, webhooks, user provisioning, advisory locks and the event store all draw from it. Ceiling = workers × (`DB_POOL_SIZE` + 2 for the health probe pool): 8 gunicorn workers × (8 + 2) = 80, under Postgres `max_connections` (default 100, minus superuser-reserved and migration/admin sessions). Raise it only together with `max_connections` or a PgBouncer. Minimum effective value is 2 |
| `DEAD_LETTER_DIR` | — (in-package `logs/`) | `core/settings.py` | Event-bus dead-letter logs, one file per worker. Mount it in production, or a redeploy drops events not yet replayed |
| `DEEPL_API_KEY` | — | `core/settings.py`, `infrastructure/translation/deepl_client.py` | DeepL access, required by the presets that translate with DeepL. |
| `DEEPSEEK_API_KEY` | — | `core/settings.py`, `infrastructure/llm/registry.py` | DeepSeek access |
| `DOCUMENT_CHUNK_OVERLAP` | `200` | `core/settings.py` | Characters of overlap between document chunks. |
| `DOCUMENT_CHUNK_SIZE` | `1000` | `core/settings.py` | Characters per document chunk for semantic retrieval. |
| `DOCUMENT_EXTRACTION_TIMEOUT_SECONDS` | `60` | `core/settings.py` | Timeout for extracting text from an uploaded document. |
| `DOCUMENT_INDEX_MAX_CHARS` | `1000000` | `core/settings.py` | Maximum characters of a document that are indexed. |
| `DOCUMENT_INDEX_QUEUE_MAXSIZE` | `200` | `core/settings.py` | Document-indexing queue capacity. |
| `DOCUMENT_INDEX_WORKER_COUNT` | `2` | `core/settings.py` | Document-indexing worker count. |
| `DOCUMENT_SEMANTIC_RETRIEVAL_ENABLED` | `false` | `core/settings.py` | Semantic retrieval for uploads |
| `EMAIL_VERIFICATION_CUTOFF` | — | `core/settings.py` | ISO-8601 UTC time. Accounts created before it skip the gate (grandfathered). Set it in the deploy that switches to `enforce`. A value that does not parse grandfathers nobody and logs an error |
| `EMAIL_VERIFICATION_MODE` | `observe` | `core/settings.py` | Gate on the FREE monthly credit grant and API key creation for accounts whose email is not verified. `observe` counts them in `reasoner_unverified_access_total` and allows; `enforce` withholds the grant and refuses key creation with 403 `email_unverified`. See `docs/plans/email-verification-2026-11-12.md` |
| `ENABLE_LEGACY_API_KEY` | `false` | `core/settings.py` | Accept the legacy single shared API key. |
| `ENABLE_MCP_HTTP` | `false` | `core/settings.py` | Mount the MCP server over HTTP (stdio otherwise). Needs the `mcp` extra. |
| `ENCRYPTION_FORMAT` | `v1` | `security/encryption.py` | Ciphertext format version for encrypted fields. |
| `ENCRYPTION_KEY` | — | `security/encryption.py` | Key for encrypting stored secrets. |
| `ENVIRONMENT` | `development` | `core/settings.py`, `security/encryption.py` | Deployment environment. `production` turns on the startup guards (`TRUSTED_PROXIES`, secrets, sandbox mode). |
| `ERROR_DB_PATH` | — | `core/settings.py` | SQLite path for the error log. Empty uses the in-package default. |
| `EVENT_RETENTION_DAYS` | `365` | `core/settings.py` | Days of events kept when compaction runs. |
| `EVENT_STORE_BACKEND` | (computed in code) | `core/settings.py` | `postgres` or `sqlite`. Defaults to `postgres` when `DATABASE_URL` is set. |
| `EVENT_STORE_DB_PATH` | — (in-package default) | `core/settings.py` | SQLite events.db path — event store + pipeline ownership records. Point this at a mounted volume in production; the installed package dir is replaced on every redeploy |
| `EXEC_SANDBOX_ENABLED` | `false` | `core/settings.py` | Enable the code-execution sandbox (Program-of-Thoughts). |
| `EXEC_SANDBOX_MODE` | `container` | `core/settings.py` | `container` (worker service) or `subprocess` (dev only; production refuses it). |
| `EXEC_SUBPROCESS_UNSAFE_EXPOSE_SECRETS` | `false` | `core/settings.py` | Let `subprocess` mode run while the host environment holds secret-looking variables (API keys, tokens). Model-written code can read them; leave false. |
| `FEEDBACK_DB_PATH` | — (in-package default) | `core/settings.py` | SQLite feedback.db path. Same rationale as `EVENT_STORE_DB_PATH` |
| `GOOGLE_API_KEY` | — | `infrastructure/llm/providers/direct.py` | Google Gemini access |
| `HISTORY_STORAGE_DIR` | — (in-package `history/`) | `core/settings.py` | Run-history directory (one subdirectory per owner). Keep it off the directory that holds the `*.db` files |
| `JEV_MODE` | `active` | `core/settings.py` | `active`: jev routes; HyperGate's LLM sub-agents run only when jev fails, times out, or answers below the confidence gate (`JEV_ACCEPT_*` in `core/constants_limits.py`). Each decision is logged as `jev_route {...}`. `shadow`: the LLM sub-agents route and jev is logged beside them as `jev_shadow {...}`. `off`: jev is never called — **the kill switch**. Anything else reads as `off`. Needs `OPENROUTER_API_KEY`; without it jev stays off and startup logs a warning |
| `JEV_MODEL` | `typesafe/jev-1.13` | `core/settings.py` | Pinned model id. The served id is a dated snapshot and is logged per call |
| `JWT_SECRET_KEY` | — | `core/settings.py` | Secret for verifying session JWTs. |
| `LANGFUSE_HOST` | — | `infrastructure/observability/langfuse_subscriber.py` | Langfuse host URL. |
| `LANGFUSE_PUBLIC_KEY` | — | `core/settings.py`, `infrastructure/observability/langfuse_subscriber.py` | Langfuse public key; tracing is on when both Langfuse keys are set. |
| `LANGFUSE_SECRET_KEY` | — | `core/settings.py`, `infrastructure/observability/langfuse_subscriber.py` | Langfuse secret key. |
| `LANGUAGE_PIVOT_ENABLED` | `true` | `core/settings.py` | Enable the language-pivot step. |
| `LANGUAGE_PROBE_ENABLED` | `false` | `core/settings.py` | Enable the cross-lingual probe (premium canary presets). |
| `LLM_CONCURRENCY_LIMIT` | `30` | `infrastructure/llm/router.py` | Global cap on concurrent LLM calls. |
| `LLM_CONCURRENCY_LIMIT_PER_MODEL` | — | `infrastructure/llm/router.py` | Per-model concurrency cap. Empty means no per-model cap. |
| `LLM_JSON_MODE_ENABLED` | `true` | `core/settings.py` | Request provider JSON mode where supported. |
| `LOG_JSON` | `false` | `core/settings.py` | Emit logs as JSON. |
| `LOG_LEVEL` | `INFO` | `core/settings.py` | Logging level |
| `MAINTENANCE_LOOP_ENABLED` | `true` | `core/settings.py` | Run reservation sweep, unsettled-run replay and row pruning inside the API process. |
| `MEMORY_LIMIT_MB` | `4096` | `core/settings.py` | Process memory hard limit (MB). |
| `MEMORY_WARNING_MB` | `3072` | `core/settings.py` | Process memory warning threshold (MB). |
| `METRICS_ALLOWED_IPS` | `127.0.0.1,::1` | `core/settings.py` | Comma-separated IPs allowed to scrape `/metrics`. |
| `MISTRAL_API_KEY` | — | `core/settings.py` | Mistral access |
| `MULTI_PROVIDER_FALLBACK_ENABLED` | `true` | `core/settings.py` | Fall back across providers when one fails. |
| `NEMOTRON_RERANK_CONCURRENCY` | `5` | `core/settings.py` | Concurrent Nemotron rerank calls. |
| `NEMOTRON_RERANK_ENABLED` | `false` | `core/settings.py` | Enable the Nemotron reranker. |
| `NEMOTRON_RERANK_MODEL` | — | `core/settings.py` | Nemotron rerank model id. |
| `NEURO_CONFIG` | — | `neuro/config.py` | Path to a Neuro config file. |
| `NEURO_CONTEXT_IN_PROMPTS` | `true` | `core/settings.py` | Inject recalled Neuro memory into prompts (at user-message position). |
| `NEURO_CONTEXT_MAX_CHUNKS` | `5` | `core/settings.py` | Maximum recalled memory chunks per prompt. |
| `NEURO_DATA_DIR` | — (`~/.neuro`) | `core/settings.py` | Neuro long-term-memory data directory. Mount it in production |
| `NEURO_EMBEDDING_FALLBACK_MODELS` | `openai/text-embedding-3-small,baai/bge-m3` | `core/settings.py` | Comma-separated fallback embedding models. |
| `NEURO_EMBEDDING_MODEL` | `qwen/qwen3-embedding-8b` | `core/settings.py` | Embedding model for Neuro |
| `NEURO_INTERNAL_KEY` | — | `core/settings.py` | Shared key for internal Neuro endpoints. |
| `NEURO_REASONING_FALLBACK_MODELS` | (computed in code) | `core/settings.py` | Comma-separated fallback models for Neuro recall/learn. |
| `NEURO_REASONING_MODEL` | `openai/gpt-4o-mini` | `core/settings.py` | Model for Neuro recall/learn |
| `NEURO_RECALL_TIMEOUT_SECONDS` | `10.0` | `core/settings.py` | Timeout for a Neuro recall call. |
| `NOTIFICATION_EMAIL` | — | `core/settings.py` | Address that receives operator notifications. |
| `NVIDIA_API_KEY` | — | `core/settings.py` | NVIDIA NIM access. |
| `OLLAMA_API_KEY` | — | `infrastructure/llm/registry.py` | Key for local Ollama models (Ollama itself needs none; this marks the provider usable). |
| `OLLAMA_BASE_URL` | `http://localhost:11434` | `core/settings.py`, `infrastructure/llm/registry.py` | Ollama server URL. |
| `OPENAI_API_KEY` | — | `core/settings.py` | Direct OpenAI access |
| `OPENROUTER_API_KEY` | — | `core/settings.py`, `infrastructure/llm/image_generation.py` +2 | Primary LLM access key |
| `OPENROUTER_APP_TITLE` | `Reasoner` | `core/settings.py` | App title sent to OpenRouter for analytics. |
| `OPENROUTER_HTTP_REFERER` | `https://github.com/Reasoner` | `core/settings.py` | Referer sent to OpenRouter for rank tracking. |
| `OPENROUTER_WEB_SEARCH_ENABLED` | `true` | `core/settings.py` | Allow OpenRouter's built-in web search. |
| `PATH` | — | `infrastructure/execution/subprocess_executor.py` | Standard executable search path; read by the subprocess sandbox when it builds a child environment. |
| `PAYPAL_CLIENT_ID` | — | `infrastructure/billing/paypal_adapter.py` | PayPal client id. |
| `PAYPAL_CLIENT_SECRET` | — | `infrastructure/billing/paypal_adapter.py` | PayPal client secret. |
| `PAYPAL_ENTERPRISE_PLAN_ID` | — | `infrastructure/billing/paypal_adapter.py` | PayPal plan id for the Enterprise tier. |
| `PAYPAL_ENV` | `sandbox` | `infrastructure/billing/paypal_adapter.py` | `sandbox` or `live`. |
| `PAYPAL_PRO_PLAN_ID` | — | `infrastructure/billing/paypal_adapter.py` | PayPal plan id for the Pro tier. |
| `PAYPAL_WEBHOOK_ID` | — | `infrastructure/billing/paypal_adapter.py`, `infrastructure/billing/webhooks.py` | PayPal webhook id used to verify webhook signatures. |
| `PERPLEXITY_API_KEY` | — | `core/settings.py`, `neuro/config.py` | Perplexity Sonar access |
| `PERPLEXITY_SEARCH_TIER` | `sonar-pro` | `core/settings.py` | Perplexity Sonar model tier for search. |
| `PRESET_TIER_ENFORCEMENT_ENABLED` | `false` | `core/settings.py` | Return an early HTTP 403 (before credit reservation) when a caller's tier is below the preset's required tier. Premium presets are already refused at runtime either way, as an SSE `PRESET_TIER_REQUIRED` frame after reservation; this flag only changes when and how the refusal surfaces |
| `PRISM_CLASSIFIER_ENABLED` | `false` | `core/settings.py` | Enable the Prism research classifier. |
| `PRISM_FILE_SEARCH_ENABLED` | `false` | `core/settings.py` | Enable file search in the Prism loop. |
| `PRISM_RERANK_ENABLED` | `false` | `core/settings.py` | Enable reranking in the Prism loop. |
| `PRISM_RESEARCHER_ENABLED` | `false` | `core/settings.py` | Enable the Prism researcher stage. |
| `PROMETHEUS_MULTIPROC_DIR` | — | `api/metrics.py` | Directory for Prometheus multiprocess mode (multi-worker metrics). |
| `PROMPT_CACHE_ENABLED` | `true` | `core/settings.py` | Use provider prompt caching. |
| `PROMPT_CACHE_TTL` | `1h` | `core/settings.py` | Prompt-cache lifetime, e.g. `1h`. |
| `PROMPT_HARDENING_ENABLED` | `true` | `core/settings.py` | Apply `harden_system_prompt()` to phase and sub-agent system prompts. |
| `PROPAGATION_RESISTANCE_ENFORCE` | `false` | `core/settings.py` | `true` makes the propagation-resistance floor a hard routing constraint (soft otherwise). |
| `PROPAGATION_RESISTANCE_FLOOR` | `0.60` | `core/settings.py` | Minimum propagation-resistance score; `0.0` disables the check. |
| `RATE_LIMITER_MODE` | `redis` | `core/settings.py` | Rate-limiter state backend: `memory` or `redis`. |
| `RATE_LIMITER_REDIS_FAILURE_MODE` | `fail_closed` | `core/settings.py` | `fail_closed` denies requests when Redis is down; `fail_open` falls back to per-worker in-memory limiting. |
| `RATE_LIMIT_BURST` | `10` | `core/settings.py` | Burst allowance |
| `RATE_LIMIT_PER_HOUR` | `1000` | `core/settings.py` | Per-hour request limit |
| `RATE_LIMIT_PER_MINUTE` | `60` | `core/settings.py` | Per-minute request limit |
| `REASONER_API_KEY` | — | `api/mcp/context.py` | API key the MCP server uses to call the backend. |
| `REASONER_SKIP_DOTENV` | — | `core/settings.py` | `true` skips loading `.env` (tests). |
| `REDIS_MAX_CONNECTIONS` | `100` | `core/settings.py`, `infrastructure/valkey/client.py` | Redis pool size. Fallback for `VALKEY_MAX_CONNECTIONS`. |
| `REDIS_URL` | — | `application/services/health_service.py`, `core/settings.py` +3 | Redis URL. Fallback for `VALKEY_URL`. |
| `REQUEST_TIMEOUT_SECONDS` | `300.0` | `core/settings.py` | Per-request timeout (seconds). |
| `RERANK_API_BASE` | `https://openrouter.ai/api/v1` | `core/settings.py` | Base URL for the rerank API. |
| `RESEND_API_KEY` | — | `core/settings.py` | Resend email API key. |
| `RESEND_FROM_ADDRESS` | `Reasoner <notifications@reasoner.app>` | `core/settings.py` | From address for outgoing email. |
| `RUN_CACHE_DIR` | — (in-package `cache/`) | `core/settings.py` | Run-replay cache directory. Mount it in production, or a redeploy drops every cached run |
| `SANDBOX_MAX_CONCURRENCY` | `4` | `infrastructure/execution/sandbox_worker/app.py` | Concurrent jobs in the sandbox worker. |
| `SANDBOX_WORKER_HOST` | `0.0.0.0` | `infrastructure/execution/sandbox_worker/__main__.py` | Sandbox worker bind host. |
| `SANDBOX_WORKER_ID` | — | `infrastructure/execution/sandbox_worker/docker_runner.py` | Identifier the sandbox worker reports. |
| `SANDBOX_WORKER_PORT` | `8901` | `infrastructure/execution/sandbox_worker/__main__.py` | Sandbox worker bind port. |
| `SANDBOX_WORKER_TOKEN` | — | `core/settings.py`, `infrastructure/execution/sandbox_worker/app.py` | Shared token between API and sandbox worker. |
| `SANDBOX_WORKER_URL` | `http://sandbox-worker:8901` | `core/settings.py` | URL the API uses to reach the sandbox worker. |
| `SCRAPE_USER_AGENT` | a browser-like User-Agent string | `core/settings.py` | User-Agent for the page scraper. |
| `SENTRY_DSN` | — | `core/settings.py` | Sentry DSN. Unset disables Sentry. |
| `SENTRY_TRACES_SAMPLE_RATE` | `0.1` | `core/settings.py` | Sentry sampling rate |
| `SERVER_HOST` | `127.0.0.1` | `core/settings.py` | FastAPI bind host |
| `SERVER_PORT` | `8003` | `core/settings.py` | FastAPI bind port |
| `SPEND_CAP_MONTHLY_USD` | `0.0` | `core/settings.py` | Monthly spend ceiling in USD; `0.0` means none. |
| `SPEND_CAP_PER_RUN_USD` | `0.0` | `core/settings.py` | Per-run spend ceiling in USD; `0.0` means none. |
| `STAKES_POLICY_MODE` | `off` | `core/settings.py` | High-stakes (health, law, finance) policy, English and Greek regex detection in HyperGate, plus a model detector (`stakes_detector`, a sixth parallel Phase-1 call; it only adds what the regex missed, at confidence >= `STAKES_MODEL_MIN_CONFIDENCE`). `off`: nothing. `shadow`: detect and log `HyperGate stakes ...`, decision unchanged except `stakes` is recorded. `active`: `direct`/`web_search` become a `pipeline` run on a grounded method (`research`, or the classifier's pick if `cove`/`research`). Never changes the user's tier. A method the user named is left alone. Anything else reads as `off`. Also in `active`: VERIFIED in a high-stakes run needs a reviewed PRIMARY authority source (`domain/authority_sources.py`, seed rows unreviewed, so none count until reviewed). Health runs are never saved to Neuro in any mode. Metrics: `reasoner_stakes_detected_total{domain,source}`, `reasoner_stakes_policy_rerouted_total{from_action}`. In `active`, retrieved sources are re-ordered primary-first before synthesis |
| `STRIPE_ENTERPRISE_PRICE_ID` | — | `infrastructure/billing/stripe_adapter.py` | Stripe price id for the Enterprise tier. |
| `STRIPE_PRO_PRICE_ID` | — | `infrastructure/billing/stripe_adapter.py` | Stripe price id for the Pro tier. |
| `STRIPE_SECRET_KEY` | — | `core/settings.py`, `infrastructure/billing/stripe_adapter.py` | Stripe secret key. |
| `STRIPE_WEBHOOK_SECRET` | — | `infrastructure/billing/webhooks.py` | Stripe webhook signing secret. |
| `SUPABASE_SERVICE_ROLE_KEY` | — | `core/settings.py` | Supabase service-role key (server side only). |
| `SUPABASE_URL` | — | `core/settings.py` | Supabase project URL. |
| `TAVILY_API_KEY` | — | `core/settings.py` | Tavily Search API key. |
| `TAVILY_SEARCH_ENABLED` | `true` | `core/settings.py` | Enable the Tavily adapter. |
| `TOKEN_CACHING` | `true` | `core/settings.py` | Enable token caching. |
| `TOKEN_CONTEXT_COMPRESSION` | `true` | `core/settings.py` | Compress context to save tokens. |
| `TOKEN_DYNAMIC_BUDGETS` | `true` | `core/settings.py` | Scale token budgets with problem complexity. |
| `TOKEN_NEURO_COMPRESSION` | `false` | `core/settings.py` | Compress recalled Neuro memory. |
| `TOKEN_PROMPT_COMPRESSION` | `true` | `core/settings.py` | Compress prompts to save tokens. |
| `TRUSTED_PROXIES` | — | `core/settings.py` | Comma-separated proxy IPs/CIDRs whose `X-Forwarded-For` is believed. Required when `ENVIRONMENT=production`: startup is refused when empty, because every client behind the proxy would share one rate-limit and anonymous-trial bucket |
| `UPLOAD_MAX_FILES` | `10` | `core/settings.py` | Maximum files per upload request. |
| `UPLOAD_REQUIRE_MIME_VALIDATION` | `true` | `core/settings.py` | Reject uploads whose content does not match the declared MIME type. |
| `UPLOAD_STORAGE_DIR` | — (in-package default) | `core/settings.py` | Upload storage directory. Point this at a mounted volume in production; the installed package dir is replaced on every redeploy |
| `USE_SUBAGENT_ENHANCEMENT` | `false` | `core/settings.py` | Run enhancement through sub-agents. |
| `USE_SUBAGENT_SYNTHESIS` | `false` | `core/settings.py` | Run synthesis through sub-agents. |
| `UVICORN_HOST` | `127.0.0.1` | `core/settings.py` | Uvicorn bind host |
| `UVICORN_WORKERS` | `1` | `core/settings.py` | Uvicorn worker processes. |
| `VALKEY_CONNECT_TIMEOUT_SECONDS` | `2.0` | `core/settings.py` | Valkey connect timeout (seconds). The test suite sets it low: its default lane runs without Valkey. |
| `VALKEY_MAX_CONNECTIONS` | (computed in code) | `core/settings.py`, `infrastructure/valkey/client.py` | Valkey pool size. Defaults to `REDIS_MAX_CONNECTIONS`. |
| `VALKEY_URL` | (computed in code) | `application/services/health_service.py`, `core/settings.py` +3 | Valkey URL. Defaults to `REDIS_URL`. |
| `WATERMARK_EGRESS_LAYER_A` | `true` | `core/settings.py` | Apply watermark layer A to output. |
| `WATERMARK_IMAGE_STRIP_GENERATED` | `true` | `core/settings.py` | Strip watermarks from generated images. |
| `WATERMARK_IMAGE_STRIP_UPLOADS` | `true` | `core/settings.py` | Strip watermarks from uploaded images. |
| `WATERMARK_INGRESS_INSPECT` | `true` | `core/settings.py` | Inspect incoming text for watermarks. |
| `WATERMARK_LAYER_B_ENABLED` | `true` | `core/settings.py` | Enable watermark layer B. |
| `WATERMARK_LAYER_B_STRATEGY` | `paraphrase` | `core/settings.py` | Layer B strategy (default `paraphrase`). |
| `WORKFLOW_RUNNER_ENABLED` | `true` | `core/settings.py` | Run methods through the workflow runner, where the quality gate retries and can end a run. |
| `WS_CONNECT_RATE_LIMIT_PER_MINUTE` | `20` | `core/settings.py` | WebSocket connection attempts per minute per client. |
| `WS_TICKET_TTL_SECONDS` | `30` | `core/settings.py` | WebSocket ticket lifetime in seconds. |
| `XAI_API_KEY` | — | `core/settings.py`, `infrastructure/llm/registry.py` | xAI Grok access |
<!-- /gen -->
