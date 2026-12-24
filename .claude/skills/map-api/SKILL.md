---
name: map-api
description: Folder map of src/reasoner/api — FastAPI HTTP/SSE/WebSocket/MCP driving adapters. Use when adding or changing endpoints, SSE streaming, auth dependencies, middleware, CSRF, billing/credits routes, or MCP tools, to find the right file without searching.
folders:
  - src/reasoner/api
---

# src/reasoner/api — Folder Map

**Purpose:** Driving adapters. Translates HTTP requests, SSE streams, WebSocket frames, and MCP tool calls into application-layer calls. No business logic lives here — routes call `application/handlers` and `application/services`. Three adapters share the same application core: HTTP routes (`routes/`), MCP tools (`mcp/`), and WebSocket (`routes/websocket.py`).

## Root files

| File | What it does |
|------|--------------|
| `__init__.py` (20KB) | App factory + `lifespan`; CORS, middleware, router mounting, CSRF token route, `/api/metrics`, active-user loop. Routes live in `routes/`. |
| `admin_auth.py` | Shared `verify_admin_key` / `require_admin_key` primitive used by all five admin call sites. |
| `auth_deps.py` | `require_csrf` (exempts authenticated `rsn_` keys). The one rate limiter is `rate_limit_deps._get_rate_limiter_instance`. |
| `components.py` | `get_architecture_components()` — lazy event store + CQRS handler registry. Routes call it as `components.get_architecture_components()`; tests patch it here. |
| `billing_router.py` | Stripe/PayPal checkout, portal, subscription, webhook endpoints. |
| `cache.py` | Two-tier response cache (memory + disk) with pruning; `_cache_key`, `get_cache_stats`, `clear_memory_cache`. |
| `client_ip.py` | `get_client_ip` — trusted-proxy-aware; only trusts X-Forwarded-For from `TRUSTED_PROXIES`. |
| `cron.py` | Periodic background job bodies: `run_reservation_sweep`, `run_unsettled_replay`, `run_neuro_maintenance`. |
| `maintenance.py` | In-process loop started in the lifespan (`MAINTENANCE_LOOP_ENABLED`): one worker per interval takes the Valkey lock `maintenance:lock`, then runs the sweep, the unsettled replay and the dead-letter and feedback prunes, each isolated. |
| `csrf.py` | Stateless double-submit CSRF via HMAC-SHA256; must match the Next.js frontend implementation. |
| `dependencies.py` (19KB) | SaaS auth DI: resolves API keys/JWTs to users (calls the `AuthPort` adapter directly), user provisioning, key scopes, the API-key service, persistence checks and the per-request tier. Re-exports `user_provisioning` and `service_providers`. |
| `credit_deps.py` | Credit gates: `_get_credit_service`, the monthly allowance top-up, `require_credits`, `insufficient_credits` (every 402), `reserve_or_402`. |
| `quota_deps.py` | Quota and plan-tier gates: `check_quota`, `claim_quota_slot` / `release_quota_slot`, `check_preset_access`, `_get_quota_service`. |
| `rate_limit_deps.py` | The shared `RateLimiter` (`_get_rate_limiter_instance`) and the `check_rate_limit` dependency. |
| `error_handler.py` | Global exception handlers (HTTP, validation, generic); persists errors with request context. `register_error_handlers`. |
| `history.py` | Local run-history persistence helpers (`HistoryEntry`, `_list_history`, `_save_history_entry`). |
| `idempotency_http.py` | `register_run_or_error` — HTTP translation of the app-layer idempotency guard for `client_run_id`. |
| `metrics.py` | Prometheus scrape endpoint + `QueryTimer`. With `PROMETHEUS_MULTIPROC_DIR` set it merges every gunicorn worker's samples (`MultiProcessCollector`). Metric *definitions* live in `reasoner/metrics.py`. |
| `middleware.py` | `SecurityHeadersMiddleware`, `AuditMiddleware` (IP anonymization, URL sanitizing), `MemoryLimitMiddleware`, `RequestTimeoutMiddleware`. |
| `phase_executor.py` | Phase→router-role hints and `get_phase_start_models`. Nothing else: `_LEGACY_CRITICAL` (fatality) and `run_phase_with_keepalive` both left in Phase B-1 — fatality is `PhaseStep.critical` alone, keepalives come from `execution/sse_observer.keepalive_ticker`. |
| `run_admission.py` | `admit_run()` + `Admission` — the one admission sequence (legacy-auth gate, preset-tier gate, anonymous cap, `client_run_id` claim, credit reservation) every HTTP pipeline route calls; `MeteredSSEResponse` releases the hold of a stream the client dropped before its first frame. `tests/architecture/test_run_admission.py` enforces it. MCP tools keep their own sequence. |
| `run_observability.py` | `CreditSink` + `PrometheusObserver` — concrete bindings for `run_metering.metered()` protocols. |
| `saas_router.py` | `/me`, quota status, data export, account deletion, auth-event logging. Export and deletion run the `user_data.py` registry. |
| `service_providers.py` | FastAPI providers for `PresetService`, `PipelineService`, `SearchService`, `WatermarkService`, the event bus and event store. |
| `schemas.py` | All Pydantic request/response models (`RunRequest`, `FollowupRequest`, `GenerateImageRequest`, …). |
| `user_data.py` | The user-data registry: `user_data_stores()` (every store, in erase order), `data_stores()` (without `profile`/`identity`), `ACCOUNT_STORE_NAMES`. Export, `/api/account/delete` and `/api/user/data` all iterate it (DAT-10/11). |
| `user_provisioning.py` | Per-worker provisioning cache (`PROVISION_CACHE_TTL_SECONDS`, `forget_provisioned_user`) and `_get_provision_pool`. |
| `sentry.py` | `init_sentry` — error tracking init. |
| `serializers.py` | Shim → `application/services/serializers.py`. Import from there in new code. |
| `sse_utils.py` | SSE frame formatting `_event`, WS fan-out `_broadcast_ws`, `_persist_event`. |
| `stop_token.py` | Stop tokens for anonymous runs: `new_anonymous_owner` mints one per run, only its hash is stored as the run's owner, and `/api/stop` checks it with `stop_token_matches`. The token goes only to the caller, on its own SSE stream. |
| `streaming.py` | Core SSE generators: `run_stream`, `run_followup_stream`, `run_stream_cached`, widget events, phase sub-agent lookup. |

## execution/

| File | What it does |
|------|--------------|
| `cancel.py` | `StreamingConnectionContext` — cancellation + WS broadcast wiring. |
| `direct.py` | HyperGate DIRECT/WEB_SEARCH streaming path with model fallback (`_stream_direct_answer`). |
| `pipeline.py` | `PipelineExecutionService` — preflight, then hand the run to `WorkflowRunner`, then postflight. It no longer executes phases itself; that second loop was deleted in Phase B-1. |
| `sse_observer.py` | `SseRunObserver` (the `PhaseObserver` that turns a phase into SSE frames, WS broadcasts and event-store writes) and `keepalive_ticker`. |
| `web_search.py` | `_stream_web_search_results`. |

## routes/

| File | What it does |
|------|--------------|
| `account_keys.py` | User-owned API keys: create (plaintext shown once), list, revoke. |
| `admin.py` | Admin ops: compaction, dead-letter list/replay, neuro maintenance, ACR status/leaderboard/profile/mode. |
| `agent.py` | Bearer-key agent API: `agent_tools`, `agent_run` (SSE), `agent_run_sync`, metered. |
| `context.py` | `run_with_context` — external context integration. |
| `credits.py` | Balance, ledger, credit pricing, admin grants. |
| `errors.py` | `POST /api/error-report` (client, unauthenticated) + admin error log. |
| `estimate.py` | `POST /api/estimate` — token/cost/duration estimate without running. |
| `feedback.py` | Feedback submission + admin stats. |
| `gate.py` | `POST /api/gate` — HyperGate decision without executing the pipeline. |
| `gdpr.py` | `erase_user_data`: the registry's data stores, not the account itself. |
| `health.py` | `/api/health` (always 200, body says what is degraded; the UI reads it) and `/api/ready` (503 when a probe reports an error; the Docker HEALTHCHECK and deploy smoke test use it). Public response omits internals. |
| `history.py` | History list/tagged/get/delete/clear. |
| `images.py` | Image generation with credit reserve/release, auto model select, provenance scrub. |
| `keys.py` | Provider API-key status + validation. |
| `legacy_widgets.py` | Weather, stocks, calculator, discover. |
| `pipelines.py` | Event-store stats, list/status/delete pipelines, resume (sync + SSE), ownership check. |
| `run.py` | `/api/run`, `/api/run-followup`, `/api/search`, `DELETE /api/cache`, `/api/stop`, their metering wrappers, and `stop_run` (shared with the WebSocket stop). |
| `provenance.py` | Inspect/scrub/rewrite AI-provenance carriers in text and image metadata (C2PA/EXIF/XMP). |
| `telemetry.py` | Read-only harness scorecard. |
| `uploads.py` | Upload, list, fetch, delete files. |
| `websocket.py` | Ticket issue → handshake auth → `pipeline_websocket` live updates + stats. |
| `widgets.py` | UI status, presets/models listing, suggestions, widget execute/list/detect. |

## mcp/

| File | What it does |
|------|--------------|
| `__init__.py` | `build_mcp_server` — optional `mcp` extra; a driving adapter peer to HTTP. |
| `context.py` | Per-call bearer auth for MCP (`resolve_caller`, `McpAuthError`) — no FastAPI DI available here. |
| `tools.py` | Tool definitions; thin translation to the same calls `routes/agent.py` makes, with idempotency + billing. |

## Key entry points & gotchas

- App is built in `__init__.py`; `asgi.py` at repo root exposes it. Routers mount there, plus `saas_router.py` and `billing_router.py`.
- Streaming path: run route → `application/handlers` `RunPipelineCommandHandler` → `execution/pipeline.py` → `streaming.py` SSE generators → `sse_utils._event`.
- HyperGate DIRECT/WEB_SEARCH answers bypass the pipeline entirely via `execution/direct.py`.
- Serializers moved out: use `application/services/serializers.py`, not `api/serializers.py`.
- CSRF is double-submit HMAC — backend `csrf.py` and the Next.js proxy must agree. `CSRF_ENFORCE_BACKEND=false` in CI.
- `credit_deps`, `quota_deps` and `rate_limit_deps` read helpers owned by `dependencies` (`_persistence_is_configured`, `resolve_request_tier`, `_resolve_user_tier`, `get_current_user`, ...) as `deps.<name>`, so a test patches those on `dependencies` and patches a gate's own names on its module.
- Two auth surfaces exist: `dependencies.py` (SaaS user/JWT/rsn_ key, with `credit_deps`, `quota_deps` and `rate_limit_deps` beside it) and `admin_auth.py` (admin key). Pick the matching one; don't add a third.
