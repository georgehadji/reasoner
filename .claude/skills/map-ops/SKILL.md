---
name: map-ops
description: Folder map of scripts/, .githooks/, .github/workflows/, migrations/, sdk/, benchmarks/, nginx/, audit/, plans/, repo-level skills/, plus root entry points, config files, and which directories are runtime junk. Use for CI gates, ratchets, DB migrations, the TypeScript SDK, or orienting outside src/ and ui-next/.
folders:
  - scripts
  - .githooks
  - .github
  - migrations
  - sdk
  - benchmarks
  - nginx
---

# Ops, tooling, and repo root — Folder Map

**Purpose:** Everything outside the application code: CI gates and ratchets, git hooks, database migrations, the published TypeScript SDK, benchmarks, deployment configs, and the repo's root entry points.

## scripts/ — CI gates, ratchets, maintenance

| File | What it does |
|------|--------------|
| `ci-local.sh` | Local mirror of the GitHub Actions gates. Run before pushing. |
| `check_no_registry_bypass.py` | CI guard: `application/`, `domain/`, `core/` must not import `infrastructure.llm.registry` directly. |
| `count_importlinter_exceptions.py` | Semantic counter for `.importlinter` `ignore_imports` — the exception ratchet. |
| `ruff_ratchet.py` | Ratchet for `ruff check src/` violation count. |
| `backfill_stripe_customer_metadata.py` | One-off: writes `reasoner_user_id` onto Stripe customers named by `subscriptions` rows. Dry run unless `--apply`; never overwrites a different owner. |
| `mypy_ratchet.py` | Ratchet for `mypy src/reasoner` violation count. |
| `silent_failure_ratchet.py` | Ratchet for `except Exception` handlers that leave no signal (no raise, no `degraded()`, body only pass/return/sub-WARNING logging). AST-based; `tests/unit/test_silent_failure_detector.py` pins what it counts. |
| `vulture_ratchet.py` | P-5 dead-code ratchet: `vulture src/` findings except `unused variable` (FastAPI `Depends` params). Tests are not reachability roots, so test-only callers count as dead. **Advisory** (`continue-on-error` in test.yml, `advisory` in ci-local.sh) until the pilot ends. |
| `vulture_whitelist.py` | vulture false positives, one symbol per line with its reason. Adding one lowers the ratchet count. |
| `package_coverage_gate.py` | Per-package coverage floor read from `coverage.xml`. |
| `check_skill_maps.py` | Compares the folders each `.claude/skills/map-*` skill declares against `.map-manifest.json` and reports which map a new or deleted file made stale. `--update` re-baselines. Wired into `.githooks/pre-commit` as a warning. |
| `gen_environment_doc.py` | Writes the `<!-- gen:env -->` table in `docs/ENVIRONMENT.md` from an AST scan of every `os.getenv`/`os.environ` read under `src/`; descriptions live in its `DOCS` dict. `--check` exits non-zero when the table is stale. |
| `scan-secrets.py` | Secret scanner for API keys and tokens in source. |
| `gen_third_party_notices.py` | Writes `THIRD_PARTY_NOTICES.md` from `requirements.lock.txt` (licences via importlib.metadata, so run it where the lock is installed) and the non-dev entries of `ui-next/package-lock.json`. Stdlib only; `MANUAL` holds hand-checked licences for packages whose metadata names none. |
| `lock_requirements.sh` | Regenerates both hash-locked lockfiles (`requirements.lock.txt`, `requirements-sandbox-worker.lock.txt`) with pip-compile; run under Python 3.15. |
| `pin_base_images.sh` | Pins every bare `FROM`/`image:` reference in tracked Dockerfiles, compose files and workflow services to its current digest (bash 3.2 and BSD sed safe); already pinned references are left to Dependabot. |
| `caddy_smoke.sh` | `caddy validate` on `Caddyfile.prod`, rejects explicit redirects, then one HTTPS request through it to a stub upstream (test.yml `caddy` job, `ci-local.sh deploy`). Needs docker. |
| `ci_docker_mirror.sh` | CI only: points the runner's Docker daemon at `mirror.gcr.io`, because anonymous Docker Hub pulls from shared runners fail. Used by two `test.yml` jobs. |
| `update_mindmap_meta.py` | Post-commit: patches live counts into `ARCHITECTURE_MINDMAP.md` and regenerates `ui-next/src/lib/capabilities.generated.ts`. |
| `update_openrouter_catalogue.py` | Refreshes the bundled OpenRouter model catalogue. |
| `validate_presets.py` | Validates every preset in the registry. |
| `gen_method_phases.py` | Writes `ui-next/src/lib/method-phases.generated.ts` (each method's phase plan for the run card) from the flows' `get_phases`. `tests/unit/test_method_phases_generated.py` fails on drift. |
| `generate_preset_docs.py` | Regenerates `docs/methods_and_presets.md` and `docs/preset-phase-model-matrix.md` from `domain/preset_registry.py`. Both are pure projections of the registry; nothing produced them before, so they rotted. `--check` exits 1 when stale, for CI. |
| `capture_article_baseline.py` | Captures and updates the Article pipeline golden baseline. |
| `migrate_events_sqlite_to_pg.py` | SQLite to PostgreSQL event store migration. |
| `migrate_encryption_v2.py` | Re-encrypts events missing the v2 envelope or blind index. |
| `backfill_upload_usage.py` | One-off, after Alembic `20261021_000100`: sets each user's `upload_usage` from the files on disk. Dry run unless `--apply`. |
| `migrate_history_layout.py` | One-off per deployment: moves flat `history/<id>.json` into owner directories, then writes the `.layout-v2` marker. Dry run unless `--apply`. |
| `start_all.py` | Server launcher (mirrors `src/reasoner/start_all.py`). |

## .githooks/ and .github/workflows/

| File | What it does |
|------|--------------|
| `.githooks/pre-commit` | Tracked pre-commit hook — survives clone, unlike untracked `.git/hooks`. |
| `.githooks/pre-push` | Runs `scripts/ci-local.sh`. |
| `.githooks/README.md` | How to enable via `core.hooksPath`. |
| `workflows/test.yml` | Test suite. |
| `workflows/coverage.yml` | Coverage gate. |
| `workflows/pr-architecture.yml` | Import-linter, ratchets, registry-bypass guard. |
| `workflows/security.yml` | Secret scan and security checks. |
| `workflows/self-healing-ci.yml` | healing-profile, loop1-static, loop2-runtime, loop3-evolutionary, verification. Coverage 60% fail / 80% warn. |
| `workflows/release-sdk.yml` | Publishes the TypeScript SDK. |
| `workflows/order-dependence.yml` | Nightly: the fast suite under pytest-randomly with seeds 1, 2 and 3, to catch order-dependent tests. |

## migrations/ — PostgreSQL schema

| File | What it adds |
|------|--------------|
| `001_saas_init.sql` | Base SaaS schema. |
| `002_auth_audit.sql` | Auth audit log. |
| `003_add_indexes.sql` | Indexes. |
| `004_failed_webhook_events.sql` | Billing dead-letter table. |
| `005_account_deletion_log.sql` | GDPR deletion log. |
| `006_call_telemetry.sql` | Per-call telemetry (ACR Phase 1). |
| `007_credits_and_api_keys.sql` | Credit ledger and user API keys. |
| `008_encryption_indexes.sql` | Blind-index columns. |
| `alembic/env.py`, `alembic/script.py.mako` | Alembic config and template (`alembic.ini` lives at repo root). |
| `alembic/versions/df9629e72f17_baseline.py` | Baseline of the whole schema. |
| `alembic/versions/20260501_*_add_paypal_and_rename_external_cols.py` | PayPal support, provider-specific column names. |
| `alembic/versions/20260502_*_add_oauth_columns.py` | `auth_provider` and `avatar_url` on users. |
| `alembic/versions/20260929_*_add_account_deletion_log.py` | `account_deletion_log` table (mirrors `005_account_deletion_log.sql`, which Alembic never runs). |
| `alembic/versions/20261021_*_credits_keys_and_event_constraints.py` | Idempotent, expand-only: `user_credits`, `credit_ledger` (+ unique `(user_id, reference_id)`), Postgres `api_keys`, `failed_webhook_events`, `events_default`, the `events`/`snapshots` unique keys the upserts need, and 008's `DROP INDEX idx_events_type`. Alembic is the schema authority; the raw `.sql` files are reference only. Enforced by `tests/integration/test_alembic_schema_contract.py` (CI job `alembic-schema-contract`, Postgres 16). |
| `alembic/versions/20261021_000001_subscription_last_event_at.py` | `subscriptions.last_event_at` (webhook ordering guard) and drops the baseline's NOT NULL on `current_period_start`/`_end`, which the repository never wrote, so first-time subscription inserts failed. |
| `alembic/versions/20261021_000100_add_upload_usage.py` | `upload_usage` table behind the upload quota (PER-8). Run `scripts/backfill_upload_usage.py` after it. |
| `alembic/versions/20261021_000150_merge_heads.py` | Joins `…000001` (billing) and `…000100` (storage), which both revised `…000000`. No schema change. |
| `alembic/versions/20261021_000200_webhook_lease.py` | `processed_webhooks.status` / `claimed_at`: the webhook claim is a lease a crashed worker's retry can take after `WEBHOOK_LEASE_SECONDS`. Creates the table when absent (it was made only by the receiver at first use). |
| `alembic/versions/20261029_000300_api_key_run_scope.py` | Audit 5 SEC-19, Q1 step 1: backfills the `run` scope onto every existing API key and adds `api_keys.last_run_at`. Step 2, 30 days after deploy, removes `run` from keys with neither `write` nor a recorded run. |
| `alembic/versions/20261114_000800_credit_ledger_reserve_index.py` | Partial index `idx_credit_ledger_reserve_created ON credit_ledger (created_at) WHERE reference_id LIKE '%:reserve'` for the orphaned-reservation sweep. The colon is escaped (`\:`) because `op.execute` reads `:reserve` as a bind parameter. |
| `alembic/versions/20261201_000900_events_version_unique.py` | Audit 8 WS1-2: partial unique index `uq_events_aggregate_version ON events(aggregate_id, aggregate_type, version) WHERE version > 0`. Stops and names duplicates instead of deleting; plain (not CONCURRENTLY) because Postgres cannot build one concurrently on a partitioned table. |
| `alembic/versions/20261201_001000_drop_events_search_index.py` | Drops `idx_events_search` (nothing read it; every insert rewrote it). Plain `DROP INDEX`: `DROP INDEX CONCURRENTLY` is refused on a partitioned index. |
| `alembic/versions/20261201_001100_recheck_subscription_indexes.py` | Rebuilds `uq_subscriptions_*` through `build_index_concurrently` on a database where 000400 left an INVALID index. |
| `alembic/versions/20261201_001200_pipeline_owners.py` | `pipeline_owners` table for `PostgresPipelineOwnershipRepository`; copies the rows of the SQLite file at `EVENT_STORE_DB_PATH` once (audit 8 WS6-4). |
| `alembic/versions/20261201_001300_scrub_deletion_log_user_agent.py` | Nulls `account_deletion_log.user_agent`; the column stays for rolling deploys (audit 8 D10). |
| `alembic/versions/20261203_000100_subscription_past_due_since.py` | Adds `subscriptions.past_due_since` and backfills it for rows already `past_due`; the start of the 7-day grace window (audit 8 WS3-10). Current head. |
| `alembic/versions/20261216_000100_subscription_activated_at.py` | Adds `subscriptions.activated_at`, set when a row first holds a live status, so refunding a row that was never live does not claw back credits. Existing rows are backfilled as activated. |
| `alembic/versions/20261217_000100_aggregates_read_model.py` | Rebuilds `aggregates` rows that version-0 records (audit copies, refused runs) had written; the table is the read model of the replayed stream only. |

## sdk/ — published TypeScript client

| Path | What it is |
|------|-----------|
| `contract/events.json`, `contract/tools.json`, `contract/openapi-digest.json` | The pinned contract the backend must keep satisfying (`tests/test_sdk_contract.py`, `tests/test_agent_tools_contract.py`). |
| `typescript/src/client.ts` | The public client surface. |
| `typescript/src/http.ts`, `typescript/src/sse.ts` | Transport; the SSE reader handles frames split across multi-byte characters. |
| `typescript/src/events.ts`, `types.ts`, `errors.ts`, `index.ts` | Event and type definitions, error classes, barrel export. |
| `typescript/test/*.test.ts` | client, contract, sse, errors tests. |
| `typescript/dist/` | Build output — generated, do not edit. |

## benchmarks/

`high_stakes/` holds the high-stakes reliability corpus: `cases.jsonl` (questions, no invented reference answers), `route_eval.py` (free offline regex routing recall) and `BASELINE.md` (recorded numbers and what is not yet measured).

`verified_label/` scores the VERIFIED label: `bench.py` runs Reasoner against one model, the same model with search and an equal-cost vote (its `run` spends money; `demo` does not), and `local_server.py` starts Reasoner locally with a throwaway Pro user, runs one command against it and stops it.

## Deployment and other folders

| Path | What it is |
|------|-----------|
| `nginx/nginx.conf` | Reverse-proxy config (see also `Caddyfile`, `Caddyfile.prod`). |
| `audit/01..06_*.md` | Six-part audit set: executive summary, findings register, implementation plan, implementation instructions, architecture review, testing gaps. |
| `plans/` | `PRODUCTION_READINESS_PLAN.md`, `architecture_risk_mitigation_plan.md`. |
| `skills/` | Repo-level skills separate from `.claude/skills/`: `llm-routing-optimizer`, `reasoner-preset-manager`, `reasoner-test-generator`. |
| `graphify/`, `graphify-out/` | Knowledge-graph tooling and its generated output, rebuilt by post-commit and post-checkout hooks. |
| `deepseek-harness/` | Standalone experiment harness. |

## Repo root — the files that matter

| File | What it does |
|------|--------------|
| `main.py` | CLI shim to `reasoner.main`. |
| `asgi.py` | ASGI app for uvicorn (`uvicorn asgi:app --port 8003`). |
| `start_all.py`, `start_all.bat`, `restart_servers.bat`, `kill_servers.py` | Start and stop backend plus frontend. |
| `mcp_server.py` | MCP server entry point. |
| `pyproject.toml`, `requirements.txt`, `requirements.lock.txt` | Package metadata and dependencies; the lock is hash-pinned (`scripts/lock_requirements.sh`) and is what the image installs. `requirements-sandbox-worker.txt` names the sandbox worker's packages, constrained by that lock; the worker image installs `requirements-sandbox-worker.lock.txt`, hash-pinned at the API's versions. |
| `pytest.ini` | Test paths, markers, parallel options, coverage config. |
| `.importlinter` | Layer contracts and the ignored-import exception list (ratcheted). |
| `.pre-commit-config.yaml` | Pre-commit hooks. |
| `alembic.ini` | Migration config. |
| `Dockerfile`, `docker-compose.yml`, `docker-compose.observability.yml`, `docker-entrypoint.sh`, `.dockerignore` | Container build and stack, including the `sandbox-worker` service. The entrypoint refuses to start when workers × `MEMORY_LIMIT_MB` + 160 MiB exceeds the container's cgroup limit, and empties `PROMETHEUS_MULTIPROC_DIR`. |
| `THIRD_PARTY_NOTICES.md` | Generated licence list for both images; see `scripts/gen_third_party_notices.py`. |
| `docker-compose.oracle.yml` | Oracle Cloud Always Free override (`docs/DEPLOY_ORACLE.md`): production Caddyfile, pinned subnet for `TRUSTED_PROXIES`, 3 GB backend budget, sandbox behind a profile. |
| `gunicorn.conf.py` | Gunicorn hooks only: `child_exit` marks a dead worker's Prometheus multiprocess files dead. |
| `Caddyfile`, `Caddyfile.prod` | Edge and TLS. |
| `.env.example` | Every supported environment variable with sample values. |
| `CLAUDE.md`, `AGENTS.md`, `README.md`, `CONTRIBUTING.md`, `CHANGELOG.md`, `LICENSE`, `AUTHORS` | Project documentation. |

**Also at root:** many historical audit reports, plans, transcripts, and scratch scripts (`*_report.md`, `check_*.py`, `find_*.py`, `temp_*.py`, root-level `test_*.py`, `pytest_full_output*.txt`, `todo.md` / `todo.txt`, `*.log`). Not load-bearing — do not treat them as current specs, and do not add more.

## Runtime and generated directories (never edit or commit)

`cache/`, `history/`, `uploads/`, `logs/`, `graphify-out/`, `src/reasoner/graphify-out/`, `.reports/`, `.benchmarks/`, `.hypothesis/`, `.ruff_cache/`, `.import_linter_cache/`, `.worktrees/`, `.tmp_manual_temp/`, `node_modules/`, `ui-next/.next/`, `sdk/typescript/dist/`, and the SQLite files `errors.db` and `feedback.db`.

## Key gotchas

- Run `scripts/ci-local.sh` before pushing; it is the same gate set CI runs.
- Ratchets only go down. If `ruff_ratchet.py` or `mypy_ratchet.py` fails, fix violations instead of raising the number; same for `.importlinter` exceptions.
- `ui-next/src/lib/capabilities.generated.ts` and the `ARCHITECTURE_MINDMAP.md` counters are written by `update_mindmap_meta.py` post-commit — edit the script, not its outputs.
- `sdk/contract/*.json` is a published contract with tests pinning it. Changing an event or tool shape means updating contract and SDK together.
- Two skill directories exist: `.claude/skills/` (agent-facing, including these maps) and `skills/` (repo-level). Check both before writing a new one.
