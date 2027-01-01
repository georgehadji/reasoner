---
name: map-tests
description: Folder map of tests/ — 525 pytest files, their thematic groups, the conftest fixtures and utils factories/mocks, markers, and how to run subsets. Use to find existing coverage for a module before writing a new test, or to pick the right marker and fixture.
folders:
  - tests
---

# tests — Folder Map

**Purpose:** The pytest suite. 381 files sit flat in `tests/`, grouped by filename prefix rather than directory; four subdirectories hold the exceptions (`architecture/`, `integration/`, `unit/`, `utils/`). Before writing a new test, look for the prefix group that already covers the module.

## Running

```bash
python -m pytest tests/ -v
```

```bash
python -m pytest tests/ -v -m "not slow and not integration"
```

```bash
pytest tests/ --cov=src/reasoner --cov-report=html
```

`pytest.ini` sets `asyncio_mode = auto`, `pythonpath = src` and `--durations=10`, but no `-n`: pass `-n 4 --dist loadscope` yourself (CLAUDE.md §4 says why).

## Markers

| Marker | Meaning |
|--------|---------|
| `slow` | Long-running; deselect with `-m "not slow"`. |
| `integration` | Needs a live backend or external service. |
| `unit` | Fast isolated unit test. |
| `timeout` | Threshold enforced by pytest-timeout. |
| `docker` | Needs a reachable Docker daemon; auto-skipped otherwise. |

## Fixtures and helpers

| File | What it provides |
|------|------------------|
| `tests/conftest.py` | `auto_clean_state` — autouse cleanup between tests. `_REQUIRED` turns a skip into a session failure when its flag is set: `REQUIRE_MCP=1` (the `mcp-extra` job) or `REQUIRE_PG=1` (the `alembic-schema-contract` job, which runs every `tests/integration/*.py` that reads `REASONER_TEST_PG_DSN`). |
| `tests/integration/conftest.py` | `base_url`, `test_timeout`, `csrf_token`, `api_client` — live-server integration harness. |
| `tests/utils/mocks.py` | `MockEventStore`, `MockNLI`, `MockLLM`, `create_mock_redis`. (`MockLLMProvider` was deleted with `ports.BaseLLMProvider` in P2 — it had no callers; subclass `llm.base.BaseLLMProvider` for a provider double.) |
| `tests/utils/async_helpers.py` | `async_run`, `await_all`, `create_future`. |
| `tests/utils/subprocess_env.py` | `subprocess_env(**overrides)`: a copy of `os.environ` with `<repo>/src` prepended to `PYTHONPATH`. Pass it as `env=` to every child Python process that imports `reasoner`; pytest.ini's `pythonpath` reaches only the pytest process. |

## Subdirectories

| Directory | Files |
|-----------|-------|
| `architecture/` (18) | `test_layer_boundaries.py`, `test_domain_modules.py`, `test_models_split.py`, `test_event_emission.py`, `test_integration_events.py`, `test_sse_events.py`, `test_regression_bugs.py` — hexagonal boundary and event-contract enforcement — plus `test_run_admission.py` (every pipeline route calls `admit_run` and `metered`), `test_importlinter_retirement_headers.py` (every `.importlinter` contract-2 exception sits under a `# retire:` header naming its port and owner), `test_ci_local_limits.py` (`scripts/ci-local.sh` gates at the limits CI uses), and `test_unreachable_after_try.py`, which flags any statement following a `try` that every branch already leaves (the shape that hid the per-phase quality gate; coverage cannot see it because the enclosing loop still runs). |
| `integration/` (14) | `test_preset_pipeline.py`, `test_provenance_api.py`, `test_call_telemetry_store.py`, `test_sandbox_escape.py`, plus `test_audit8_phase3_pg.py` (live Postgres: concurrent store init, version conflicts, INVALID-index repair, ownership, erase), `test_audit8_phase4_pg.py` (live Postgres: retention prunes, the maintenance try-lock, the deletion-log user-agent scrub), `ownership_contract.py` (the `PipelineOwnershipPort` contract both repos run), `conftest.py` and `sse_utils.py`. |
| `unit/` (117) | Evolution Agent (`test_evolution_agent`: diagnosis ranking, guarded proposals, the report applies nothing), ACR (`test_adaptive_routing`, `test_utility_scorer`, `test_constraints`, `test_capability_registry`, `test_online_learning`, `test_acr_learning_wiring` (Phase 6 wiring: flags off = never built, reward-purity refusals, shared SQLite posteriors, store outage, shadow/advisory/adaptive with a property test over presets), `test_benchmarks`, `test_call_telemetry`, `test_acr_coverage`), watermark (`test_watermark_layer_a`, `_rules`, `_spans`, `_properties`, `_image_png/jpeg/webp/isobmff`, `_image_facade`, `_generated_images`), presets (`test_preset_bloc_diversity`, `test_preset_model_uniqueness`, `test_delphi_expert_routing` — the Delphi panel must be 4 distinct cross-bloc models, see docs/ENSEMBLE_DIVERSITY.md §4, `test_model_alias_honesty` — an alias must not name a vendor/version it does not serve, presets must not route the deprecated ones, and a caller who does gets a warning naming the replacement, `test_catalogue_source` — only src/reasoner/domain/openrouter_models.json may be loaded (a stale root copy once caused 124 false "dead model" hits), `test_pricing_resolver`), spend (`test_spend_limits`, `test_spend_cap_enforcement`), Prism (`test_prism_classifier`, `test_prism_research`), language (`test_language_pivot`, `test_language_probe`), plus numbered regressions `test_regression_BUG001-003`, `test_silent_failure_detector` (the shapes the silent-failure ratchet counts and the ones it deliberately does not), `test_quality_retry_hint` (a quality-gate retry carries the judge's hint, wrapped, and skips the token cache that holds the failed answer), `test_synthesis_step_payload` (every method's Synthesis step serializes with `_ser_synthesis`, so `core_solution`, sources and citations reach the client), `test_synthesis_prose_fallback` (prose rebuilt from JSON-only synthesis keeps string action steps), `test_ser_5_coding_files` (coding's final frame carries file contents), `test_sse_phase_error_fatal` (phase error frames carry `fatal`), `test_phase_failures_reach_the_user` (only a critical phase failure is fatal; brainstorming, an all-null synthesis and a failed evidence search never end silently), `test_hypergate_degraded_response` (a degraded provider reply surfaces as its error, not a parse crash), `test_health_probe_latency` (Postgres and Valkey probes run in parallel inside the UI's 3s timeout), and `test_method_phases_generated` (the run card's generated phase plans match the flows)), and the high-stakes set (`test_stakes_patterns` EN+EL positives and near-misses, `test_stakes_policy` reroute table and the `STAKES_POLICY_MODE` choke point, `test_high_stakes_policy` authority tiers and the health Neuro guard, `test_stakes_scope` jurisdiction chain and as-of date, `test_stakes_facts`, `test_stakes_route_eval`, `test_auth_adapter_production_guard` (production never serves the local HS256 adapter) missing facts, gate stakes block and `RunRequest.facts`, `test_answerability` the refer/caveat table and pipeline hook, `test_evidence_reconcile` and `test_evidence_search_refs` label capping). `test_verified_label_bench`: the VERIFIED-label benchmark scores, gates and stops correctly. `test_reply_type_tolerance`: every method on replies with oddly typed fields, offline; malformed replies parse in bounded time. `test_watermark_image_orientation`: a cleaned photo shows the same way up and keeps nothing else. `test_cli_exit_codes`: a failed command-line run prints one line and exits 1. |
| `utils/` (3) | Shared mocks and async helpers (not tests). |

## Top-level groups (382 files)

| Prefix | Count | Covers |
|--------|------:|--------|
| `test_saas_*` | 16 | Quota (service, repo, cached, integration), subscriptions, Stripe adapter + webhooks, auth integration, rate limiting per user, run state, stop ownership, preset tier enforcement, IP anonymization, history. |
| `test_api_*` | 10 | Auth deps (including the CSRF exemption for API keys), middleware, schemas validation, exception handling, presets/models, widget execute, caches, phase errors, API keys. |
| `test_arch_*` | 9 | Architectural risks: dead letter, fallback masking, streaming closure, pipeline-state resilience, system-prompt drift, worker mode, mixin migration, registry consistency, integration methods. |
| `test_article_*` | 8 | Article pipeline: adapters, parsing, router, presets, follow-up scoping, golden set, regressions. |
| `test_pipeline_*` | 8 | Flow and DAG, field descriptor, state split, resume, ownership repo, service contract, fixes. |
| `test_phase_*` | 3 | `test_phase_span` (PhaseSpan drives an injected Clock, so latency assertions do not depend on the OS timer), `test_phase_subagents_base`, and `test_phase_quality_gate` — drives `PipelineExecutionService.execute_run` with a phase that fails its quality check once, proving the per-phase gate, the retry and `reset_phase_state` actually execute. |
| `test_e2e_*` | 7 | Budget presets (real + mock), comprehensive, real API, real pipeline, relationships, article discovery. |
| `test_event_*` | 7 | Event bus (backpressure, isolation), event store (concurrency, GDPR ownership), emission service, event types. |
| `test_neuro_*` | 6 | Agent-id isolation, cache wiring, CLI, fallback providers, Perplexity provider, safe indexing. |
| `test_websocket_*` / `test_ws_*` | 6 | Auth, authz, manager, sharding, security, tickets. |
| `test_auth_*` | 2 | Rate limiter deps; Supabase JWT checks (local pre-check, negative cache, off-loop verify). |
| `test_bugfix*_` / `test_bug0*` / `test_defect_hunt_fixes` | 12 | Named regression cases (enum resume, JSON repair, language preservation, token-cache clock, circuit-breaker half-open, truncated JSON, runstate eviction, rounds 1-3, defect-hunt fixes). |
| `test_core_*`, `test_constants`, `test_temperature*` | 6 | Constants, protocol, temperatures and strategy. |
| `test_image_*`, `test_images_metering`, `test_ocr` | 5 | Image generation, routes, model selection, metering, OCR. |
| `test_rate_limiter_*`, `test_circuit_breaker` | 4 | Concurrency, edge cases, sharding, breaker states. |
| `test_search_*`, `test_brave_media_search`, `test_perplexity_*`, `test_deep_read`, `test_context_vetting`, `test_cohere_rerank` | 8 | Search clients, media search, vetting, deep read, reranking. |
| `test_security`, `test_sanitization*`, `test_prompt_injection`, `test_io_security`, `test_encryption`, `test_persuasion_defense`, `test_csrf_clock_jump`, `test_error_store_sql_safety` | 10 | Security surface. |
| `test_mind_virus_resistance` | 1 | Propagation resistance (docs/MIND_VIRUS_MITIGATION.md): prompt hardening, external-content wrapping, Neuro recall rendering, resistance routing, shape detection. Two tests fail closed on invariants that hold by *omission* — recalled memory never entering a system prompt, and Phase-2 generators staying blind to each other. Read the linked section before relaxing either. |
| `test_code_execution_safety`, `test_container_sandbox`, `test_sandbox_worker` | 3 | Sandbox execution and escape hardening. |
| `test_file_search_tenancy`, `test_body_and_parse_limits`, `test_sandbox_bulkhead`, `test_widget_guards`, `test_upload_config`, `test_neuro_anonymous_tenant` | 6 | Audit PR 5 (input limits, tenant isolation): owner-checked file search, request-body caps and the killable PDF/DOCX parser, sandbox output/concurrency caps, widget rate limits and loop-blocking, upload MIME/quota/libmagic, no shared anonymous Neuro tenant. |
| `test_request_boundary` | 1 | Bug hunt 2026-12-31: a question gets one verdict on all three run endpoints, large attachments and histories are cut before they are cleaned, a bad preset, routing, rating or lone surrogate is a 422, and a run saved under older rules cannot answer 500 on resume. |
| `test_rate_limiter_recovery`, `test_event_bus_lanes`, `test_auth_nonblocking`, `test_bounded_state` | 4 | Audit PR 7 (resilience): the Redis limiter re-probes after a cooldown and its Lua counts only allowed calls (live Lua test needs `REASONER_TEST_VALKEY_URL`), the bus drains on stop with one lane per subscriber, Supabase JWT checks run off the loop and once per request, per-run WS/Langfuse/history state stays bounded. |
| `test_langfuse_boot`, `test_declared_dependencies` | 2 | Audit 8 Phase 0: the lifespan survives `LANGFUSE_*` keys and a failing optional subscriber; every third-party import under `src/reasoner` is declared in `requirements.txt` or a `pyproject` extra; production refuses to boot without `prometheus_client`, or with a Sentry DSN and no `sentry-sdk`. |
| `test_synthesis_*`, `test_perspective*`, `test_multi_perspective_budget`, `test_{cognitive,delphi,jury}_phases`, `test_methods*` | 11 | Phase behavior per reasoning method. |
| `test_iterative_critique_score_shapes` | 1 | `scores` names a list of per-perspective objects in `perspective_phases` and an object of dimensions in `iterative_critique_phases`; the second reader used to crash on the first shape, outside the try/except meant to absorb it. |
| `test_ic_jev_critic` | 1 | Iterative Critique with jev as first critic, offline: a jev ACCEPT (all four dims ≥ `ACCEPT_SCORE`) skips the LLM critic and ends the loop; any dim below, failure, timeout, or over-long answer runs the LLM critic unchanged; shadow runs both; the prompt and the jev path share one ACCEPT rule. |
| `test_jev_router` | 1 | Jev in HyperGate, offline: adapter contract (`httpx.MockTransport`), jev's routing rule, the confidence gate, every fallback reason, an accepted verdict making zero LLM calls and a declined one running the full Phase-1 fan-out (call-counting router), shadow never altering the decision, logs a hash not the text. Its method-name leak check lives in `test_hypergate`. `conftest.py` pins `JEV_MODE=off` for the rest of the suite. |
| `test_audit2_storage` | 1 | Audit 2 PR 8: upload hash index under lock and in `UPLOAD_DIR`, atomic quota reservation, no orphan upload files, Neuro L2 dedup/quarantine/multi-writer, L1 provenance, recall slots, tenant directory digests, chunking properties (hypothesis). |
| `test_audit8_pipeline_correctness` | 1 | Audit 8 Phase 5: every flow marks its generating phase and Synthesis critical, and the runner stops at the first critical failure; IC synthesis refuses to run with no debate round; malformed LLM shapes (dict `core_solution`, string insights or flaws, bad stress entries, text confidences) are coerced, not crashed on; the high-stakes scope reaches synthesis; CLI resume starts fresh; `FinalSolution` round-trips; jury ranking is a weighted mean; the translator is built per router and its cost reaches `total_cost_usd`; uploaded attachment text is in the problem before the first phase and reaches synthesis once, without delimiter noise. |
| `test_core_ports_wiring` | 1 | `inject_core_ports()` fills every pipeline port, each entry point (stdio MCP included) calls it, and `print_presets_summary` leaves stdout open when a row raises. |
| `test_audit5_admission` | 1 | Audit 5 SEC-19: a key needs the `run` scope to start a run; the check sits in `admit_run`; key runs stamp `last_run_at`. The MCP half (SEC-18, BIL-27) is in `test_mcp_tools`. |
| `test_csrf_token_parity` | 1 | The backend accepts the CSRF token format the Next proxy mints; one golden vector is pinned here and in `ui-next/src/lib/security-server.edge-cases.test.ts`. |
| `test_article_run_routing` | 1 | An auto run that becomes an article is routed by the article preset, not the writing preset whose unrouted article roles fell to a narrating primary. Orphan `</think>` stripping is in `test_parsing`. |
| `test_explicit_method_request` | 1 | A method named in the prompt ("use the iterative-critique method") wins: HyperGate's named-method fast path, ahead of writing intent and the orchestrator's article override. |
| `test_self_refine` | 1 | Self-Refine: score parsing, the cap on a 9+ beside a HIGH/MED flaw, stop rules, the loop reaching 9, round limit, unusable evaluator, time budget, registration. |
| `unit/test_audit8_phase4` | 1 | Audit 8 Phase 4: maintenance job list, Postgres fallback lock, start jitter, Valkey erase keys, per-worker dead letters, recall off the event loop, no user agent in the deletion log. |
| `unit/test_doc_links`, `unit/test_workflow_pins` | 1 each | Audit 8 WS11-12 and WS8-14: every relative markdown link in tracked docs resolves; every workflow `uses:` is pinned to a 40-hex SHA with a `# v...` comment and every workflow declares top-level `permissions`. |
| `unit/test_environment_doc`, `unit/test_doc_paths` | 1 each | Audit 8 WS11: every env var read under `src/` is documented in `docs/ENVIRONMENT.md` and every documented one is read, `.env.example` names are a subset, the generated table is current; repo paths quoted in the README, mindmaps, CODEMAPS and ADRs exist. |
| `unit/test_audit7_phase3`, `phase4`, `phase5`, `phase6`, `phase8` | Audit 7 remediation, one file per phase (run-fatal fan-out errors, discarded cost, quality judge, and the later phases' fixes). |
| `unit/test_audit_must_fix`, `test_audit_should_fix`, `test_audit_nice_to_have` | Earlier audit findings by tier; each test fails on the code before its fix (provider error types through the router, spend-cap stop as failure, and so on). |
| `unit/test_anthropic_direct_fallback` | The direct Anthropic fallback against the installed anthropic 2.x SDK's real `create()` signature (no sampling params). |
| `unit/test_ui_method_presets` | Every slug in `ui-next/src/lib/methods.ts` has all four `<slug>[-western]-<tier>` presets. |
| `golden/renderers/*.txt` | Golden renderer outputs per method; compared by `test_renderers_golden.py`. |
| `unit/test_run_steps` | 1 | Audit A-01: unbilled run-level steps reach the web (SSE) path, not only the CLI. |
| `test_ic_time_budget` | 1 | Iterative critique stops before a debate round that, at its average pace, would not finish inside the Adversarial Debate phase timeout (reason `time_budget`), instead of the timeout cancelling the phase. |
| `test_anonymous_tier` | 1 | `ANONYMOUS_TIER` sets the plan a caller with no account gets (default free, unknown values fail closed); production refuses anything but free at startup. |
| `test_deploy_runtime` | 1 | Audit 8 Phase 7a: the backend memory budget (workers × `MEMORY_LIMIT_MB` + 160 MiB fits the container, base and Oracle override, matching `.env.example`, the entrypoint and the memory alerts); `stop_grace_period` ≥ the 660 s graceful timeout; Valkey AOF/noeviction flags; Postgres `max_connections` vs workers × pool; Prometheus and Alertmanager on loopback; every compose service named in `DEPLOY.md`; every Gauge has a `multiprocess_mode` and one scrape sums two processes; `/api/ready` 503/200; one production settings error naming every problem; Alembic's production guard; `LOG_LEVEL` reaching the root logger. |
| `test_supply_chain` | 1 | Audit 8 Phase 7b: every `FROM`, compose `image:` and workflow service image carries a digest; the backend image and the CI test lane install `requirements.lock.txt` with `--require-hashes`; the sandbox worker installs its own hash lock at the API lock's versions, pip-audited and freshness-checked; the image-smoke triggers cover `src/` and the frontend image inputs; the unused `requirements.lock` stays gone; both build contexts exclude local databases and `.env` files; both npm projects are audited and in Dependabot. |
| `test_audit3_followup_gaps` | 3 | Audit 3 follow-ups: `delete_aggregate` removes the `pipeline_owners` row (SQLite and Postgres stores); the history query handler without an event store returns nothing instead of globbing a stray directory. |
| `test_method_audit_fixes`, `test_method_audit_2_cognitive` | 2 | First method audit (writing sources reach the prompts, ToT backtracking) and the ToT, SoT, CoVE and PoT fixes of the second. Scripted `services`, no model calls, like every row below named `test_method_*`. |
| `test_method_gaps_cognitive`, `test_method_gaps_dialectical`, `test_method_gaps_generative`, `test_method_gaps_panel`, `test_method_gaps_writing` | 5 | Method gaps by family: CoVE, Self-Discover, ToT, PoT; Bayesian, Analogical, Socratic, Pre-Mortem, Dialectical; Iterative Critique, Brainstorming, Coding, Research; Debate, Jury, Delphi; Writing and Article. |
| `test_method_audit2_flows` | 1 | Method audit 2: quality rules, retry resets and parsing in the method flows. |
| `test_method_audit3_shared`, `test_method_audit3_deliberative`, `test_method_audit3_generative` | 3 | Method audit 3: shared machinery (translation pivot, phase warnings, critical first phases), the Delphi, Jury, Scientific, Bayesian and Analogical flows, and the generative flows (unretrieved links removed, sources wrapped). |
| `test_method_audit4_a`, `test_method_audit4_b`, `test_method_audit4_c`, `test_method_audit4_d`, `test_method_audit4_e` | 5 | Method audit 4, one file per package: A parsing and empty output, B flow rules, C prompts, limits and language, D drivers, translation, privacy and options, E flag-gated paths. |
| `test_method_product_decisions` | 1 | Removed methods (Cross-Language, Subagent, Image-Gen): a new request gets a 422 with the reason, a saved run still loads and resumes. |
| `test_pot_sandbox_lockdown`, `test_audit4_sandbox_followups` | 2 | PoT code execution: subprocess mode refuses to run while the host holds secrets; container-sandbox failures count as blocked, not as a failed run. |
| `test_research_no_sources`, `test_web_driver_fusion` | 2 | Synthesis is told when Research found no sources; the web driver runs fusion before the phases, as the CLI does. |
| `test_audit3_neuro_subagents` | 1 | Third defect audit: embedding fallbacks of another size, empty embeddings, cost booked for unusable subagent replies, event replay. |
| `test_audit4_replay_bus`, `test_audit4_bus` | 2 | Audit 4: audit copies drop the problem and answer, version gaps, the read-model row, bus shutdown; the shared bus under `headless.ask()`. |
| `test_audit4_erasure`, `test_audit4_maintenance` | 2 | Audit 4 follow-ups: erase order and refusal while a run is live; the maintenance loop, compaction and admin resume. |
| `test_llm_retry_accounting`, `test_cache_token_audit` | 2 | Error retries bypass the token cache and undo their writes, cancelled calls are costed; run cache, LLM response cache, cached-token pricing and prompt-size limits. |
| `test_run_stream_lifecycle`, `test_anon_stop_token` | 2 | WebSocket replay, Stop races and shutdown of a run stream; an anonymous run stops only with its own token. |
| `test_conftest_live_key` | 1 | The conftest hook that skips live-provider tests when the key is a placeholder. |
| `unit/test_flat_charge_lifetime`, `unit/test_sentry_init` | 1 each | A refunded flat charge leaves `lifetime_spent`; Sentry events are redacted before sending. |
| `test_admin_routes_guard` | 1 | Audit 8 Phase 8: every route on the admin router refuses no key, a wrong key, and the right key with a non-admin user in production; an unset key never matches. |
| `test_deadletter_replay_service`, `test_notification_subscriber`, `test_scorecard_service` | 3 | Audit 8 Phase 8: dead-letter list, replay-once and concurrent marking; notification subscriber dispatch; scorecard aggregation. |
| `test_renderers_golden` | 1 | Audit 8 Phase 8: each CLI renderer's output against `tests/golden/renderers/<method>.txt` (regenerate with `UPDATE_GOLDEN=1`, then read the diff), plus empty and malformed state. |
| Singletons | ~60 | One file each: `test_hypergate`, `test_headless`, `test_mcp_tools`, `test_sdk_contract`, `test_cqrs_parity`, `test_idempotency`, `test_run_metering`, `test_audit2_money_leaks` (settlement under cancellation and disconnect, billed resume and run-with-context), `test_credits`, `test_presets`, `test_preset_validation`, `test_models`, `test_parsing*`, `test_aggregates`, `test_domain_events`, `test_load`, `test_acceptance`, `test_codebase_audit`, `test_site_capabilities_sync`, `test_pg_pool` (shared per-worker Postgres pool, advisory locks), `test_billing_refunds_duplicates` (duplicate-subscription refund, non-USD claw-back skip, PayPal refunds), `test_credit_orphan_sweep_query` (sweep query text and lookback bound), `test_audit_ponytail_auth` (credit grant needs the admin key, MCP scope check on keys), and similar. |


## Key gotchas

- `CSRF_ENFORCE_BACKEND=false` in CI environments — no `CSRF_SECRET` is available there.
- Tests run parallel with `--dist loadscope`; anything touching a shared SQLite file or module-level singleton needs the `auto_clean_state` fixture or its own temp path.
- Real-API tests (`test_e2e_real_*`) cost money and need keys — they are marked and normally deselected.
- `unit/` holds the newer ACR and watermark work; older subsystem tests live flat in `tests/`. Check both before concluding something is untested.
- Coverage config lives in `pyproject.toml` `[tool.coverage.*]`. It used to sit in `pytest.ini`, which coverage.py never reads. `coverage.yml` gates at 60% fail / 80% warn plus per-package floors.
