# Audit remediation 8 — 2026-11-23

Status: Closed 2026-12-02. Phases 0-10 merged in PRs #268, #269, #272, #273, #274, #277, #278,
#280, #281, #289, #290 (Phase 10), #291 (Phase 9) and #292 (Phase 9 review follow-ups); #293
(the agent sync-timeout test) and the Phase 11 PR from `audit8-phase11-docs` close it. The
re-score is section 1a of `docs/audits/audit-8-2026-11-23.md`. D1 (the placeholder values) is
still the owner's to supply; until then those pages stay `noindex`. Items left open are listed
under "Deferred" below and in the Phase 11 outcome. WS3-8, WS1-8, WS1-10 and the coverage
re-measure were closed on 2026-12-03; see "Follow-up outcome" at the end.

Source: `docs/audits/audit-8-2026-11-23.md` (summary and scorecard) and
`docs/audits/audit-8-2026-11-23/ws01.md` to `ws12.md` (full record per finding: where, case,
fix, test). Baseline: main at `7b2cf8c2`. Process: Part B of
`docs/plans/production-readiness-audit-8-2026-11-23.md`.

This plan fixes the 12 "Must fix" items (11 plus WS6-1) and every "Should fix" item, inside
Reasoner's architecture: a dependency-free `domain/` and `core/`, ports in `core/ports` or
`application/ports`, adapters in `infrastructure/` and `api/`. "Nice to have" items are fixed
only where their file is already open; the rest are listed as deferred at the end.

Finding ids match the audit (`WS<workstream>-<n>`). Labels:
- VERIFIED: read or executed during the audit.
- INFERENCE: follows from the code, but nothing was executed. The phase confirms it first.
- UNKNOWN: not checked. The phase says what to check before any edit.

Each row below names the files, the fix and its layer, and the test. The longer case
description and the audit's own test wording are in the workstream file for that id; read it
before starting the row.

## Ground rules (apply to every phase)

- **Placement.** The fix goes in the layer that owns the broken rule. No guard in a lower
  layer to hide an upper-layer failure. New behaviour reaches adapters through an existing
  port. Add a port only where none exists.
- **Layering only improves.** No phase adds an `.importlinter` exception. Phase 6 is the one
  place where hidden edges become visible; its rule is written there.
- **No new exception classes under `infrastructure/`.** Use `core.exceptions`.
- **No new pattern for one case.** Reuse the idiom the module already has.
- **One test per fix** that fails before and passes after. Name it in the PR body.
- **Ratchets move in the same PR.** Ruff `--max` (2050 today) in `.github/workflows/test.yml`
  and `scripts/ci-local.sh`. Coverage floors when a phase raises coverage. Import-linter
  maxima when a phase removes an exception.
- **Billed paths** keep one admission sequence (`api/run_admission.py`) and their idempotency
  keys.
- **Propagation-resistance invariants** (`CLAUDE.md` section 5) are never weakened.
- **Schema changes** go through Alembic only. `CONCURRENTLY` builds run inside
  `autocommit_block` and check `indisvalid` afterwards (Phase 3 adds the helper).
- **`ui-next/`**: LF line endings, no raw design values, no `tailwind.config.ts`.
- **Lockfile**: edit `requirements.lock.txt` by hand, or compile on Linux under the Python
  version CI uses. A Windows compile produces a diff CI rejects.
- **Living docs**: after adding or removing a file, run
  `CSRF_ENFORCE_BACKEND=false python scripts/update_mindmap_meta.py` and
  `python scripts/check_skill_maps.py`.
- **The billed `slow`/`integration` lane is not run** by any phase unless D3 says so.
- **Gates before each PR:**
  - `python -m pytest tests/ -m "not slow and not integration" -n 4 --dist loadscope`
  - `PYTHONPATH=src lint-imports --no-cache`
  - `python scripts/ruff_ratchet.py --max <N>`
  - UI phases: `cd ui-next && npx tsc --noEmit && npx vitest run`
- **After each PR opens:** bind it, read CI, fix failures on that branch, run `/code-review`
  on the phase diff, then merge with a merge commit. No force-push.
- **Known local failures that are not regressions** (until the phase that fixes them lands):
  the MCP tests with `mcp` 2.x installed (Phase 0), `test_jev_router` slow-JEV tests under
  `-n 4` (Phase 8), `test_duration_is_measured_not_zero` on Windows (Phase 8).

## Decisions (D2-D13 approved 2026-11-24: all twelve recommendations accepted; D1 open)

D1 needs the owner's real values, so it cannot be accepted as a recommendation. Phase 9 does
not start before D1 is answered. Every other phase is unblocked. Where a recommendation says
"confirm first" or "after measuring" (D2, D6, D8), that check is still the first step of its
phase; the approval covers the rule, not a result nobody has measured yet.

| # | Findings | Question | Recommendation | Why |
|---|----------|----------|----------------|-----|
| D1 | WS9-1 | What are the real values behind the about 30 `[INPUT REQUIRED]` placeholders: prices and allowances, effective dates, governing law, retention periods, hosting region, subprocessor training policy? | **You supply the values; nothing is invented.** Until then Phase 9 adds a test that counts the placeholders and only lets the count fall, and marks the affected pages `noindex`. | `CLAUDE.md` forbids inventing facts. A count that only falls stops new placeholders and shows progress. |
| D2 | WS3-11 | Credit allowance is PRO $25 and ENT $250; the monthly spend ceiling is PRO $8 and ENT $100. Which one is right? | **First confirm whether both tables count the same dollars** (ledger debit against provider cost; UNKNOWN). Same unit: raise the ceiling to the allowance. Different units: write the markup next to both tables and add a test that ties them together. | A paid allowance the system refuses to honour is the worse failure. Credits already bound spend. |
| D3 | WS7-2 | The billed integration lane has never passed; the last run failed 271 tests with HTTP 402. Keep it, shrink it, or drop it? | **Shrink it to a smoke set of one real call per method**, with a first step that makes a 1-token call and stops on 401 or 402, and a spend limit on the key. Run it by hand before a release. It needs you to top up OpenRouter credits and approve each run. | 744 tests selected by the marker cost real money and nobody runs them. A small set that runs is worth more than a large set that rots. |
| D4 | WS7-1, WS10-2, WS11-9 | `mcp` extra: pin back to v1, or migrate the server to v2? | **Pin `mcp>=1.2,<2` now** and add a Dependabot ignore for `mcp >=2`. Treat the v2 migration as a separate task. | The code targets v1 and the v2 wheel cannot start. The pin is one line and makes 45 tests run again. |
| D5 | WS12-1 | The Verbalized Sampling stage library (about 1,040 lines) has no runtime caller, but `docs/VS.md` says it is integrated. Delete it or wire it in? | **Delete it**, with its config, verticals and shims, and correct `docs/VS.md` and `CLAUDE.md`. | No caller means no user gets it. Wiring it in is a new feature and needs its own plan. |
| D6 | WS8-1, WS10-4 | Langfuse: keep the subscriber or delete it? | **Phase 0 fixes the boot crash either way. Keep the subscriber only if a pinned `langfuse` version makes its imports succeed** and one test sends a trace to a fake client. Otherwise delete it with the `LANGFUSE_*` settings. Whether its imports match any current SDK is UNKNOWN; check first. | It has not worked since 2026-05-28 (INFERENCE) and nothing noticed. Sentry and Prometheus cover errors and metrics. |
| D7 | WS5-2 | How many runs may one user have in flight at once? | **FREE 1, PRO 3, ENTERPRISE 10; anonymous 1 per client.** A per-worker ceiling is derived from the memory budget in D8. | Today the only limits are indirect. One tenant can hold hundreds of 600-second streams. |
| D8 | WS5-1, WS8-10 | 8 workers in a 1 GiB, 1 CPU container. Fewer workers or more memory? | **3 workers at the current limit**, confirmed by measuring worker RSS under a few concurrent runs before the number is fixed. | Import RSS is about 116 MB per worker and idle use is 759 MiB at 8 workers. One CPU cannot run more than one core of Python anyway. The out-of-memory outcome is INFERENCE, so measure. |
| D9 | WS9-9, WS11-1 | The site says both "19 methods, 350+ models" and "32 methods, 515+ models". Which count is the public one? | **The generated count of distinct preset methods (25) and the catalogue count (515)**, from `CAPABILITIES`, everywhere. | 32 is the number of prompt modules in `phases/`, not methods. One generated source cannot drift. |
| D10 | WS6-10 | Retention for `auth_audit_log`, `processed_webhooks`, the telemetry tables, `query_log`, `account_deletion_log`? | **90 days** for the first three (same as audit 7 D4). **13 months** for `query_log`. Keep `account_deletion_log` rows but store a truncated IP and no user agent. These are engineering defaults, not legal advice. | Raw IP and user agent kept forever is the main exposure. `query_log` backs spend rebuilds and billing questions. |
| D11 | WS10-11, WS12-7 | `yfinance` and `yahooquery` both scrape Yahoo for one widget. Keep which? | **Keep the one `stocks.py` tries first, drop the other**, and declare `numpy` directly. Whether Yahoo's terms allow this in a paid product is a legal question this plan does not answer. | Two libraries for one source bring about 14 extra transitive packages. |
| D12 | WS10-7, WS8-8 | Images run Python 3.15, CI and the lock 3.14, mypy and the integration lane 3.12. Which version is the tested one? | **Move the CI test lane and the lock to 3.15**, and keep one 3.12 job for the documented floor. | The 3.15 images were merged on 2026-11-23 and the unit suite passed inside `python:3.15-slim` (2110 passed, 159 skipped). CI should test what ships. |
| D13 | WS3-7 | When Valkey is down, the anonymous daily cap lets every anonymous run through. Fail closed or allow a small per-process cap? | **Fail closed**: refuse anonymous runs while the counter is unreachable. | The rate limiter already fails closed by default. Anonymous runs cost real money. |

## Phases

One PR per phase. Phases in the same wave own different files and can run as parallel
sessions in separate worktrees. A later wave starts only after the phases it depends on are
merged.

| Wave | Phase | Findings | Targets | Depends on |
|------|-------|----------|---------|------------|
| 1 | 0. Boot and dependency blockers | WS8-1, WS8-2, WS10-4, WS12-7 (numpy), WS7-1, WS10-2, WS11-9 | T3, T7, T8 | D4, D6 |
| 2 | 1. Money | WS3-1, 3-3, 3-5, 3-6, 3-7, 3-8, 3-12, 3-13, WS4-1, WS3-11 | T3, T4 | Phase 0; D2, D13 |
| 2 | 3. Event store and Postgres | WS6-1, WS1-2, WS6-7, 6-2, 6-4, 6-5, 6-8, 6-11, WS5-7, 5-12 | T3, T6 | Phase 0 |
| 2 | 5. Pipeline correctness | WS2-1 to 2-8, 2-10, 2-11, WS12-3, WS3-4, WS3-2 (rest) | T3 | Phase 0 |
| 2 | 7b. Image build and supply chain | WS10-1, 10-3, 10-5, 10-6, 10-7, 10-8, 10-9, 10-13, WS8-7, 8-8 | T8 | Phase 0; D12 |
| 2 | 9. UI | WS9-1 to 9-6, 9-8, 9-9, 9-11, WS11-1, WS4-5 | T9, T10 | D1, D9 |
| 3 | 2. Admission, limits and errors | WS5-2, 5-5, 5-6, 5-11, WS4-2, 4-3, 4-4, 4-6, 4-7, WS3-15 | T5, T6 | Phase 1; D7 |
| 3 | 4. Retention, erase and maintenance | WS6-3, 6-9, 6-10, 6-13, WS5-8, 5-9, 5-10, 5-14, 5-15, WS6-14 | T3, T6 | Phases 0, 3; D10 |
| 3 | 6. Architecture ratchets | WS1-1, 1-3 to 1-7, 1-9, 1-11, WS10-10 | T1, T2 | Phase 5 |
| 4 | 7a. Deploy and runtime | WS5-1, 5-3, 5-4, WS8-3 to 8-6, 8-9 to 8-12, WS6-6, 6-12, WS11-15, K12 | T6, T8 | Phases 2, 3, 4; D8 |
| 4 | 8. Tests and CI gates | WS7-2 to 7-7, 7-10 to 7-12, WS8-13, WS7-8, 7-9 | T7 | Phases 2, 4, 7b; D3 |
| 5 | 10. Lean | WS12-1, 12-2, 12-5 (dead part), 12-6, 12-8, 12-15, WS10-11, WS2-9 | T10, lean | Phases 1-8; D5, D11 |
| 6 | 11. Docs truth and close | WS11-2 to 11-8, 11-11, 11-13, 11-14, WS1-12, WS9-12 | T10, all | Everything |

### Files that more than one phase edits

These are edited in the order shown. A phase rebases on main before it touches one.

| File | Order |
|------|-------|
| `src/reasoner/api/__init__.py` | 2 (search 503 text), 3 (SQLite refusal), 4 (gauge loop), 6 (`/api/stop`), 7a (settings check, logging) |
| `src/reasoner/application/event_bus/bus.py` | 0 (Langfuse), 4 (dead-letter path), 6 (metrics shim import) |
| `src/reasoner/application/pipeline.py` | 5 (resume, attachment context), 6 (token-cache shim import) |
| `src/reasoner/application/flows/search_phases.py` | 6 (scraper shim import), 10 (dead phases deleted) |
| `src/reasoner/api/schemas.py` | 1 (`resolution`), 2 (`AttachmentRef.file_id`) |
| `src/reasoner/api/run_admission.py` | 1 (anonymous cap), 2 (in-flight cap) |
| `src/reasoner/application/services/health_service.py` | 3 (probe pool), 7a (readiness) |
| `src/reasoner/core/settings.py` | 7a (production check), 10 (unused fields) |
| `requirements.txt`, `requirements.lock.txt` | 0, 7b, 10 |
| `.github/workflows/test.yml` | 0, 7b, 8 |
| `.github/dependabot.yml` | 0, 7b |
| `DEPLOY.md` | 7a only. Phases 3 and 4 put their deploy notes in the PR body for 7a to fold in. |

---

## Phase 0 — Boot and dependency blockers

Small and first. The backend cannot boot in production with Langfuse keys set, the image has
no Sentry or Prometheus client, and the MCP extra installs a server that cannot start.

| ID | Files | Fix and placement | Test |
|----|-------|-------------------|------|
| WS8-1 (VERIFIED by reading, not run) | `application/event_bus/bus.py:538`, `infrastructure/observability/langfuse_subscriber.py` | The bus must ask the subscriber, not read a module global through the instance. Add an `is_enabled` property on `LangfuseSubscriber` (infrastructure) and use it in `init_default_subscribers` (application). Wrap optional-subscriber wiring so a failing optional subscriber logs and is skipped; it must not stop the lifespan. | With both `LANGFUSE_*` keys set and a fake client, `init_default_subscribers` returns without raising and subscribes the handlers. Fails today with `AttributeError`. |
| WS10-4, WS8-2, WS12-7 (VERIFIED) | `requirements.txt`, `requirements.lock.txt`, `api/sentry.py`, `api/metrics.py` | Declare `sentry-sdk[fastapi]`, `prometheus-client`, `numpy`, `pyyaml`, `rich`, `click`. `langfuse` follows D6. In production, fail at boot when `SENTRY_DSN` is set but the SDK is missing, and when metrics are enabled but `prometheus_client` is missing (adapter layer; the settings stay in `core`). | A test that imports every top-level third-party name used under `src/reasoner` and asserts each is declared in `requirements.txt` (AST scan against the declared set). Fails today for the six names. |
| WS7-1, WS10-2, WS11-9 (VERIFIED) | `pyproject.toml:14`, `.github/dependabot.yml`, `.github/workflows/test.yml`, `docs/MCP.md` | Per D4: `mcp = ["mcp>=1.2,<2"]`; Dependabot ignore for `mcp` versions `>=2`; one CI job installs the extra; in CI an env flag turns the `importorskip` for `mcp` into a failure. Correct the pin and the "enforced by a test" sentence in `docs/MCP.md`. | The 42 MCP tests and the 3 paid-tool tests run and pass in CI. The job fails if they are skipped. |

Confirm first: read the last `pr-architecture` and `test` runs on main, so the CI state before
this phase is known (K3 was not reproduced locally).

**Phase 0 outcome (2026-11-24, on branch `audit8-phase0-boot-deps`, not committed).**

- CI state before: `Test` and `Security Scan` green on every recent main run.
- WS8-1 fixed and tested (`tests/test_langfuse_boot.py`, failed with `AttributeError` before).
- D6 resolved to **delete**: only langfuse 1.x exports `langfuse.model.CreateTrace` and the
  other three classes the subscriber imports, and 1.14.0 caps `httpx<0.26` while this repo
  needs `>=0.27`, so no pin can work. Deletion moved to Phase 10, because `PhaseSpan`
  (`core/observability/phase_span.py`, wired through `WorkflowRunner.span_factory`) exists only
  to feed Langfuse, and production still requires the keys (`api/__init__.py:35`). Phase 10
  deletes the subscriber, `PhaseSpan`, `span_factory`, the production key requirement, the
  settings fields, `.env.example`, `.importlinter:156` and the four test files that import it.
  Until then the subscriber is a no-op that no longer crashes boot.
- WS10-4, WS8-2, WS12-7: six names declared. `sentry-sdk[fastapi]` is held at `<3` because
  `api/error_handler.py` calls `sentry_sdk.Hub`, removed in 3.0. The lock was regenerated on
  Linux under Python 3.14 and adds rich, markdown-it-py, mdurl, pygments, prometheus-client and
  sentry-sdk. Production now refuses to boot with a Sentry DSN and no SDK, or without
  `prometheus_client`.
- WS7-1, WS10-2, WS11-9: `mcp>=1.2,<2` in `pyproject.toml`; the Dependabot ignore for `mcp`
  majors already existed; new `mcp-extra` CI job installs the extra and fails on any skipped MCP
  test (`REQUIRE_MCP=1`, hook in `tests/conftest.py`); `docs/MCP.md` corrected. The dev
  machine had mcp 2.x installed, and `tests/test_mcp_tools.py` failed to collect on it.

---

## Phase 1 — Money

Owns `application/services/billing_service.py`, `infrastructure/billing/stripe_adapter.py`,
`application/services/estimate_service.py`, `application/services/anonymous_trial_policy.py`,
`api/routes/context.py`, `api/mcp/tools.py`, `domain/credits.py`, `domain/spend_limits.py`.

| ID | Files | Fix and placement | Test |
|----|-------|-------------------|------|
| WS3-1 Must (refund VERIFIED in a mocked run; clawback refuted) | `billing_service.py:278` | `_is_duplicate_live` returns False unless `sub.status in LIVE_STATUSES`. Application layer, one line plus the import. | `customer.subscription.updated` for an ended subscription A while B is live records zero cancel and zero refund calls. Fails today. |
| WS3-3 | `billing_service.py:87, 245` | Key the clawback on the Stripe refund object id, or on `refund:<charge>:<amount_refunded>` and claw back only the difference from earlier rows for that charge. Keeps idempotency. | Two `charge.refunded` events for one charge (500 then 2900 cents) take the balance from 29000 to 0. Today it stays at 24000. |
| WS3-6 | `stripe_adapter.py`, `billing_service.py` (`_resolve_user_tier`) | A live subscription whose price id maps to no tier is logged as an error and sent to the dead-letter repository through the existing port. It is not mapped to FREE. | A live event with an unknown price id leaves the user's tier unchanged and writes one dead-letter row. |
| WS3-5 | `api/schemas.py:407`, `estimate_service.py:104-120`, image route | Validate `resolution` against an allow-list (schema, api layer). Price by size or cap the size (application). Refund on failure only when no provider call completed. | An unknown or oversized `resolution` returns 422. A failed generation after a completed provider call is not refunded. |
| WS3-7 | `anonymous_trial_policy.py:99`, `run_admission.py` (`enforce_anonymous_trial_cap`) | Per D13: refuse anonymous runs when the counter is unreachable. Correct the "no real money at risk" comment. | With the counter raising, an anonymous admission is refused with the documented status. |
| WS4-1 Must (VERIFIED, 6.0 s freeze measured) | `api/routes/context.py:115-124`, `security/url_validator.py` | Delete the pre-check loop. The route never fetches these URLs, so the check protects nothing and blocks the event loop on DNS. Cap the URL count in the schema. Delete `is_safe_url` if nothing else calls it; otherwise mark it sync-only and keep it off async paths. | A request with 20 URLs and a slow resolver returns without the loop being blocked (assert no `getaddrinfo` call on the request path). More URLs than the cap returns 422. |
| WS3-12 | `api/routes/context.py` | Apply the same absolute-timeout wrapper as `run_stream`, so the reservation cannot be swept while the run is still going. | A run longer than the timeout is cancelled and its reservation released once. |
| WS3-8 (Nice to have; closes the T4 gap) | `api/mcp/tools.py` | Route MCP through `admit_run` and the shielded release. If that is not possible, wrap the gap in the same shielded release and make the doc match the 409 behaviour. | A cancelled MCP run releases its claim and reservation. |
| WS3-13 (Nice to have, same file) | `billing_service.py` | Reverse the clawback when a dispute is won. Flag non-USD clawbacks for manual handling. | One test per branch. |
| WS3-11 | `domain/credits.py`, `domain/spend_limits.py` | Per D2. | A domain test that ties the two tables together, so they cannot drift again. |

Confirm first for WS3-3: read how Stripe sends refund ids on `charge.refunded`, so the key
choice is based on the real payload.

**Phase 1 outcome (2026-11-24, on branch `audit8-phase1-money`, not committed).**

- WS3-1: `_is_duplicate_live` ignores a subscription that is not live. WS3-3: `charge.refunded`
  carries a cumulative `amount_refunded` and no refund id, so the key is
  `refund:<charge>:<cumulative cents>` and only the difference from earlier rows is clawed back
  (a legacy `refund:<charge>` row counts as fully refunded). The ledger is read in 5 pages of
  200 rows; an older first refund is clawed back twice (marked `shortcut:` in the code).
- WS3-5: `resolution` is checked against `IMAGE_GEN_ALLOWED_RESOLUTIONS` (422 otherwise) and the
  hold is priced by pixel count above 1024x1024. A short batch that already completed provider
  calls keeps its charge (`completed_images` on the failure result); a batch with no completed
  image is still refunded, because errored calls cannot be told from unbilled ones.
- WS3-6: a live Stripe subscription on an unmapped price raises `ConfigurationError`, which the
  webhook handler dead-letters; the stored tier is unchanged.
- WS3-7 (D13): Valkey unreachable now refuses anonymous runs with 503 and `Retry-After`.
- WS4-1: the DNS pre-check is deleted; the URL count is capped at 20 in the schema.
  `is_safe_url` stays, marked sync-only. WS3-12: `/api/run-with-context` has the absolute
  timeout (504, one release).
- WS3-11 (D2): PRO and ENTERPRISE `monthly_usd` are 25.00 and 250.00, tied to
  `TIER_MONTHLY_CREDITS` by a test. Financial exposure for those tiers rises, as accepted.
- Deferred (Nice to have): WS3-8 (MCP through `admit_run`) and WS3-13 (reverse a won dispute).
- Pre-existing, not touched: three tests fail on a clean main on this Windows machine
  (psutil parser timeout, duration measurement, local Valkey credentials).

---

## Phase 2 — Admission, limits and errors

Owns `api/run_admission.py` (after Phase 1), `infrastructure/redis/run_state.py`,
`infrastructure/rate_limiter.py`, `api/middleware.py`, `api/error_handler.py`,
`api/routes/uploads.py`, `infrastructure/uploader.py`, `api/routes/estimate.py`,
`api/routes/widgets.py`, `api/billing_router.py`, `infrastructure/auth/supabase_adapter.py`.

| ID | Files | Fix and placement | Test |
|----|-------|-------------------|------|
| WS5-2 Must (VERIFIED by reading) | `run_admission.py:211-320`, `run_state.py`, `domain` tier table | In `admit_run`, before the reservation, so a refusal holds nothing: a Valkey counter `inflight:<user>` raised at admission and lowered in the same release path that frees the run claim, with a TTL as the crash backstop. Above the D7 limit: 429 with `Retry-After`. A per-worker ceiling as a second gate. The counter goes through the existing run-state adapter; limits live in the domain tier table. | Admissions beyond the tier limit are refused and hold no reservation. A finished, failed or cancelled run lowers the counter exactly once. |
| WS4-2 | `middleware.py:46-68`, `estimate.py`, `widgets.py`, `POST /api/stop` | Default body limit about 256 KB. List the routes that carry large bodies in `per_path` with their real ceiling. Add `Depends(check_rate_limit)` to the unlimited routes. | A 1 MB body to `/api/estimate` returns 413. `/api/run` with a full attachment still passes. The unlimited routes return 429 past the bucket. |
| WS4-3 | `error_handler.py:65-132, 206-265` | Store and send to Sentry only 5xx and unexpected errors. For 404, 405 and 422: a counter and the log line. Truncate `path`. Cap in-flight store tasks. | 300 anonymous 404s write zero error-store rows and send zero Sentry messages. |
| WS5-6 | `rate_limiter.py:137-186` | Trip the deny-all cooldown only after several failures in a row; retry the script once first. Use a blocking pool with a short timeout. Exempt cancel and health routes from fail-closed. | One transient Valkey error does not deny the next request. Five in a row do. |
| WS5-5, WS3-15 | `uploads.py:101-130`, `uploader.py:167-194`, `core/constants_limits.py:742-747` | A per-process semaphore around read plus parse. Write the upload from the spooled stream instead of joining it in memory. Lower the parse memory limit to a per-parse figure. Mark the flat charge served once the vision call returns. | Concurrent uploads above the semaphore wait instead of running. A failure after the vision call does not refund. |
| WS5-11 | `supabase_adapter.py:79-124` | Single-flight per token hash. A small dedicated executor and a timeout around the verify call. A shared Valkey cache is optional and comes after the single-flight. | 20 concurrent requests with one token make one verify call. |
| WS4-4, WS4-6, WS4-7 (Nice to have, files open) | `api/schemas.py:106`, `uploader.py`, `api/__init__.py` (`search_web`), `billing_router.py` | `file_id: FileId` plus the same check in `_get_upload_meta`. A generic 503 text for search. A rate limit on checkout and portal. | One test each. |

**Phase 2 outcome (2026-11-24, on branch `audit8-phase2-admission`, not committed).**

- WS5-2 (D7): in-flight run slots, FREE 1, PRO 3, ENTERPRISE 10, anonymous 1 per client. A Valkey
  sorted set `inflight:<owner>` (member = run reference, score = server-time expiry) is checked and
  filled by one Lua script; release is `ZREM`, so it is exactly-once. Slot taken in `admit_run`
  before the quota claim and the reservation, freed in `metered()`'s finally (first, unconditionally)
  and in `release_unstarted`. Owner full: 429 with `Retry-After`; worker full: 503. Valkey down:
  per-process owner count (degraded, not open). Per-worker ceiling 12 is provisional until the D8 RSS
  measurement in Phase 7a. The Lua script ran only against the in-memory twin locally; no live
  Valkey run.
- WS4-2: default body limit 256 KiB; `/api/run` and `/api/agent/run` (prefix match covers the
  followup and context routes) keep 16 MiB, `/neuro/learn` 1 MiB. `/api/estimate`,
  `/api/suggestions` and `/api/stop` now rate-limited.
- WS4-3: 4xx are counted and logged, never stored or sent to Sentry; `path` cut to 200 chars;
  in-flight store tasks capped at 100 (5xx still reach Sentry when the cap is hit).
- WS5-6: one retry, cooldown only after 5 failed calls in a row, blocking pool (1 s wait), `/api/stop`
  and `/api/health` pass when the limiter is unavailable (the health route has no rate-limit
  dependency today, so that half is forward-looking). Cost: with Valkey down, the first 4 calls each
  spend two connect attempts before falling back.
- WS5-5, WS3-15: per-worker parse semaphore (2), single bounded read per file (413 early), parse
  memory limit 1 GiB to 512 MiB (provisional, D8), the flat charge is kept once the vision call
  returned. Not done: writing the upload from the spooled stream; the bytes are still held once.
- WS5-11: single-flight per token hash, a 4-thread verify pool, a 5 s timeout that reads as an
  outage (not a rejection, so the token is not blacklisted). A timed-out call leaves its thread
  running until the HTTP returns, so a hung provider can fill the pool; callers then time out in turn.
- WS4-4/6/7: `AttachmentRef.file_id` uses `FileId`; `_get_upload_meta` refuses ids with a separator
  or dot; search 503 no longer echoes the provider error; checkout and portal are rate-limited.
- Retry-After is a fixed 10 s. MCP is still outside `admit_run` (WS3-8 deferred).
- Gates: full lane 6609 passed. Failing: three MCP tests (`mcp` extra not installed, fail on clean
  main) and two of the three known Windows failures; `test_audit8_auth_billing` needs
  `PYTHONPATH=src` locally. Two rate-limiter tests were made hermetic (in-memory only) because they
  relied on the first Valkey failure tripping the cooldown. import-linter 2 kept; ruff ratchet 2050;
  UI untouched. `/code-review` on the diff: no findings.

---

## Phase 3 — Event store and Postgres

Owns `infrastructure/persistence/postgres_store.py`, `event_store.py`,
`event_store_connection.py`, `pipeline_ownership_repo.py`, `billing_deadletter_repo.py`,
`pg_pool.py`, `infrastructure/llm/executor.py`, `migrations/alembic/versions/*`.
Live tests use the `reasoner-pg-test` container on port 55499.

| ID | Files | Fix and placement | Test |
|----|-------|-------------------|------|
| WS6-1 Must (VERIFIED: 6 or 7 of 8 concurrent inits failed in each of 5 rounds) | `postgres_store.py:137-263` | Alembic owns the schema. `_init_schema` does nothing when `alembic_version` exists. Otherwise it runs once under `pg_advisory_lock`. Remove the trigger and function DDL from the boot path. | 8 concurrent store inits against live Postgres all succeed and each store persists its first event. |
| WS1-2, WS6-7 | Both stores, new Alembic revision | Partial unique index on `(aggregate_id, aggregate_type, version) WHERE version > 0` (Postgres must include the partition key) and the SQLite equivalent. `save_events` turns the unique violation into a `core.exceptions` concurrency error. The revision checks for existing duplicates first and stops with a clear message if it finds any. | Saving versions `[1, 2, 2]` raises the concurrency error on both backends. |
| WS6-2 | New Alembic revision; `postgres_store.py:204` | Drop `idx_events_search` with `DROP INDEX CONCURRENTLY`. Create the blind-index GIN only if `search_events` has a caller; otherwise delete `search_events`. | The index is gone after upgrade. An insert benchmark is recorded in the PR body, not asserted. |
| WS6-8 | `migrations/alembic/versions/20261110_000400_*.py`, a migration helper | One helper for `CONCURRENTLY` builds: drop an index of that name where `NOT indisvalid`, create it, then raise if `indisvalid` is false. Use it in 000400 (safe to re-run) and add a revision that re-checks that index on databases that already ran 000400. | Live Postgres: an INVALID index of that name is replaced by a valid one. |
| WS6-4 | New `PostgresPipelineOwnershipRepository` beside `pipeline_ownership_repo.py`, Alembic revision, the place that picks the event store | Table `pipeline_owners` behind the existing `PipelineOwnershipPort`. Selected wherever `get_event_store()` selects Postgres. A one-time SQLite-to-Postgres copy script under `scripts/`. | Live Postgres: the ownership contract tests pass against both repositories. Erase then leaves no events behind for an owned pipeline. |
| WS6-5 (INFERENCE) | `executor.py:757-766` | Confirm first that `SPEND_CAP_EXCEEDED` is stored under the user id. Then make the aggregate id the run id and keep the billing subject out of identifying fields, so erase by ownership covers it. | After a spend-cap event and an erase, no event row mentions the user. |
| WS5-12 | `billing_deadletter_repo.py:39-63` | Remove `_ensure_table`. Alembic already creates the table. | The repository issues no DDL (assert on a recording connection). |
| WS5-7 | `health_service.py:27-58`, `pg_pool.py` | The health probe reuses the shared pool, or closes its old pool before replacing it. A startup check that `workers x (DB_POOL_SIZE + 2)` stays below `max_connections` minus 10. The compose `max_connections` change goes to Phase 7a. | A failing probe leaks no pool. The startup check fails when the budget is exceeded. |
| WS6-11 | `api/__init__.py:124-151`, `ENCRYPTION.md` | Production refuses `EVENT_STORE_BACKEND=sqlite`, next to the existing rate-limiter check. `ENCRYPTION.md` says the SQLite stores are for development and are not encrypted. | App creation in production mode with the SQLite backend raises a clear error. |

**Phase 3 outcome (2026-12-01, on branch `audit8-phase3-eventstore`, not committed).**

- WS6-1: `_init_schema` returns at once when `alembic_version` exists; otherwise the boot DDL runs
  under `pg_advisory_lock`. Trigger and function DDL are gone from boot. Live: 8 concurrent store
  inits on an empty database each persist their first event.
- WS1-2, WS6-7: partial unique index `uq_events_aggregate_version` on both backends, revision
  `20261201_000900`. It is a plain `CREATE UNIQUE INDEX`, not `CONCURRENTLY`: Postgres refuses that on a
  partitioned table, so writers to `events` wait for the build. The revision stops and names
  duplicates instead of deleting. On SQLite, existing duplicates skip the index with an error log
  rather than stopping boot. Conflicts raise the new `EventVersionConflictError`, carried out of the
  circuit breaker so they do not count toward opening it. `[1,2,2]` raises on both backends.
  One existing test replayed version 1 a second time to test the head version; it now delivers
  version 1 late instead.
- WS6-2: `idx_events_search` dropped (plain `DROP INDEX`; `DROP INDEX CONCURRENTLY` is refused on a
  partitioned index, a deviation from the plan). `search_events` had no caller and is deleted. Blind-index
  payload writes are unchanged. The insert benchmark is left for the PR body.
- WS6-8: `migration_helpers.build_index_concurrently`; 000400 uses it and revision `…001100`
  repairs databases that ran the old 000400. Live: an INVALID index is replaced by a valid one, and a
  rebuild over remaining duplicates fails loudly.
- WS6-4: `PostgresPipelineOwnershipRepository` lives in `pipeline_ownership_repo.py`, not a new file:
  a new module importing the application port would have been a 47th `.importlinter` exception and
  contract 1 only falls. Chosen when `EVENT_STORE_BACKEND=postgres` and `DATABASE_URL` are set; table
  from revision `…001200` and also in the boot DDL. The revision also copies
  the SQLite file's rows, once, before the workers start (review fix; a manual script left a
  window in which old runs read as unowned and could be claimed). The port contract runs against both repos; erase leaves
  no event and no owner row.
- WS6-5: CONFIRMED. The event was stored under `conversation_id or billing_subject`, so with no
  conversation id it sat under the user id. `PipelineState.run_id` (cost group) is now set by the
  run path and used as the aggregate id; the billing subject is out of the event.
- WS5-12: `_ensure_table` and its five calls removed; the repository issues no DDL.
- WS5-7: the probe keeps its own 2-connection pool, because routing it through the shared pool would
  let a saturated serving pool fail liveness and get the container killed. It now closes the pool on
  failure, keeps one pool when two probes race, and closes it at shutdown. Startup check
  `workers x (DB_POOL_SIZE + 2) < max_connections - 10` raises in production, warns elsewhere, and
  does not block when the database is unreachable.
- WS6-11: production with `EVENT_STORE_BACKEND=sqlite` raises at startup; `ENCRYPTION.md` says so.
- Gates: full lane 6652 passed; failing are three MCP tests (mcp 2.x installed, same on clean main)
  and `test_feedback::test_admin_stats_authorized` (same on clean main). Live Postgres: 39 passed
  (contract, store, Phase 3 tests). import-linter 2 kept, exceptions 46 and 50. Ruff ratchet lowered
  2050 to 2028 in `test.yml` and `ci-local.sh` (deleted code paid it down). Skill maps: rows added for
  the new files; the manifest was not re-stamped because other maps were already stale before this
  phase. UI untouched. `/code-review`: two small fixes applied (bounded pool acquire in the ownership
  repo, defensive `run_id` read). The dead active-users loop is already Phase 4 (WS5-14).
- Not done: the compose `max_connections` change (Phase 7a). The pipeline ownership copy was not run
  against a real SQLite file from a deployment.

---

## Phase 4 — Retention, erase and maintenance

Owns `api/maintenance.py`, `api/cron.py`, `infrastructure/persistence/user_data_pg.py`,
`user_data_local.py`, the telemetry stores, `neuro/server.py`, `neuro/sessions.py`.

| ID | Files | Fix and placement | Test |
|----|-------|-------------------|------|
| WS6-3, WS5-9 | `api/maintenance.py` (`_jobs`), `api/cron.py`, `compaction_service.py` | Add event compaction and `run_neuro_maintenance` to `_jobs()`. They then run under the same Valkey lock (audit 7 D1 chose the in-process loop). Remove the "external cron" wording. | `_jobs()` lists both. One loop tick calls each once. |
| WS6-10 | The owning repositories, `_jobs()`, `api/saas_router.py:73, 239` | Per D10: a prune method on each owning repository, listed in `_jobs()`. Truncate the IP before storing it. Put the telemetry database under `/app/history`. | Rows older than the retention period are gone after a tick. Newer rows stay. |
| WS6-9 | `user_data_pg.py:34-54` | Add `auth_audit_log`, `api_keys` (never `key_hash`) and `user_credits` to `EXPORT_FIELDS` and `pg_user_data_stores`. | Live Postgres: the export contains the three tables and no `key_hash`. |
| WS6-13 (Nice to have, same file) | `user_data_local.py:183-191` and the key writers | Key builders next to their writers, used by `ValkeyStore.erase`. | Keys written through the real writers are gone after erase. |
| WS5-15 | `api/maintenance.py` | Random start jitter. On a Valkey error, fall back to `pg_try_advisory_lock` instead of running unguarded. | With Valkey raising, two loops run each job once between them. |
| WS5-14, WS6-14 | `api/__init__.py:65-90, 237, 276, 323-328` | Delete the dead active-users loop, its global and its shutdown block. If the gauge is wanted, compute it in the maintenance loop under the lock. | The gauge task is not started. |
| WS5-10 | `event_bus/bus.py:35-54` | Put the dead-letter log path under the mounted history directory, from a setting like the other database paths. Use per-worker file names. | The path resolves under the configured directory, not the package directory. |
| WS5-8 | `neuro/server.py:743` | `await asyncio.to_thread(sessions.search_hot, ...)`. Measure the two `search` calls on the next lines and move them too if they block. | The handler does not call `search_hot` on the event loop thread. |

**Phase 4 outcome (2026-12-01, on branch `audit8-phase4-retention`, not committed).**

- WS6-3, WS5-9: `cron.run_compaction` (moved out of the admin route, which now calls it) and
  `run_neuro_maintenance` are in `_jobs()`, after the prunes. The "external cron" wording is gone from
  `cron.py`, the admin route and `compaction_service.py`.
- WS6-10 (D10): prunes on the owning code: `PostgresQuotaRepository.prune_query_log` (13 months),
  new `auth_audit_repo.py` (`record_auth_event`, `prune_auth_events`, 90 days; `saas_router` writes
  through it) and `webhooks.prune_processed_webhooks` (90 days). All three are in `_jobs()`.
  IP truncation already existed: `_anonymize_ip` has run on every stored IP since before
  `account_deletion_log` was created, so only the user agent needed to go. `delete_account` no longer
  stores it, and revision `20261201_001300` nulls the stored ones. The column stays for rolling deploys.
- Telemetry (part of WS6-10): no path change and no prune. `phase_telemetry`, `run_telemetry` and
  `llm_call_telemetry` have no production writer; every production `PipelineOrchestrator` is built
  with `telemetry_store=None`, and the leaderboard and scorecard only read. Deleting the stores is
  left to Phase 10 (Lean).
- WS6-9: `user_credits`, `auth_audit_log` and `api_keys` (never `key_hash`) are exported and erased.
  `api_keys` is an account store and `user_credits` a billing store, so `DELETE /api/user/data` keeps
  both: that route can be called with an API key, and erasing the balance would reset the ceilings.
- WS6-13: `gate_allowance_key` (run_admission), `subscription_key` (renamed from `_cache_key`) and
  `user_bucket_patterns` (rate_limiter) sit next to their writers. `ValkeyStore.erase` uses them; the
  gate pattern lives in `api` and is passed in by the registry, since infrastructure may not import api.
- WS5-15: start jitter `secrets.randbelow(61)` seconds (`random` would add a bandit B311 finding). On a Valkey error the pass runs under
  `pg_pool.try_advisory_lock`, held while the jobs run; with no `DATABASE_URL` it runs unguarded. The
  try-lock stops two passes overlapping, but not a second pass later in the same interval, so with
  Valkey down the jobs can run up to once per worker per interval. They are idempotent.
- WS5-14, WS6-14: the active-users loop, its pool global, its shutdown block and the
  `reasoner_active_users_total` gauge are deleted, not moved. Metrics here are per worker with no
  multiprocess mode, so a gauge set only by the lock holder would read 0 on most scrapes. With the
  gauge gone, no `query_log (created_at)` index is needed (WS6-14).
- WS5-10: `DEAD_LETTER_DIR` (compose: `/app/history/dead-letter`); file per worker,
  `dead_letter_events-<pid>.jsonl`, rotated to `…-<pid>-<timestamp>.jsonl`. Replay reads every file
  in the directory, off the event loop.
- WS5-8: `search_hot`, `l1.search` and `l2.search` all run in `asyncio.to_thread`. L1 and L2 can
  re-read a whole index from disk on a change, so they block like the hot scan. Their state is an
  immutable snapshot swapped by assignment, so the reader thread is safe.
- Gates: see the PR body. `/code-review`: four nits, none fixed: the Valkey lock TTL can expire during a
  very long pass, the repeated-pass note above, the fallback lock holds a pool connection for the
  pass, and old dead-letter files in the image's `logs/` are not moved (deploy note).
- Deploy notes for Phase 7a: set `DEAD_LETTER_DIR` and copy any unreplayed `logs/dead_letter_events*`
  files into it first; run revision `001300`; drop `reasoner_active_users_total` from any dashboard.

---

## Phase 5 — Pipeline correctness

Owns `application/flows/*.py` (except `search_phases.py`), `application/pipeline.py`,
`application/services/pipeline_service.py`, `infrastructure/translation/*`.

| ID | Files | Fix and placement | Test |
|----|-------|-------------------|------|
| WS2-1 Must (CONFIRMED with the real `WorkflowRunner` for CoVE and Dialectical; Article by reading) | `flows/cognitive.py`, `dialectical.py`, `article.py`, `iterative_critique.py` | Mark the first generating phase and Synthesis `critical=True` in each flow. Also make `finalize_solution` raise `PhaseError` when there is no upstream output, so a flow added later cannot repeat the bug. | Parametrised over every flow: the first generating phase fails, so no later phase runs, the run ends failed, and nothing is written to Neuro memory. Fails today. |
| WS2-2 | `flows/synthesis_phase.py:231, 313` | `scope = scope_for(state.problem) if profile else {}`. Must land before `STAKES_POLICY_MODE=active`. | A high-stakes problem produces scope and missing-facts questions. |
| WS2-8 | `flows/synthesis_phase.py:172-198` | `coerce_list` in `_reconstruct_prose`. Guard a dict `core_solution`. | A dict `core_solution` does not raise. A string `critical_insights` gives one bullet. |
| WS2-3 | `flows/perspective_phases.py:411-424` | A per-entry try/except with `safe_float(..., 0, 1)` and `coerce_list` from `core/parsing`. | One malformed entry ("40%", null, "inf", 90) loses only that entry. |
| WS2-4 | `flows/iterative_critique_phases.py:164-165, 434` | `_as_dict_list(data.get("flaws_identified"))` at the store site. | String flaws do not crash `check_convergence`. |
| WS2-7 | `flows/jury_phases.py` | `safe_float` and `coerce_list` at the listed lines. Divide the weighted sum by the total weight. | Malformed scores keep the valid results. The ranking is an average. |
| WS2-5 | `application/pipeline.py:282`, `main.py:169-215` | On resume, skip completed phases or clear the outputs of the phases about to run again. | Resuming a saved state does not double the candidates. |
| WS2-6 | `pipeline_service.py:657-700` | Rebuild every `FinalSolution` field with `.get()` defaults. Fix the wrong-dict branch. | A save and load round trip keeps evidence, scope, reliability, layout hints and the verification audit. |
| WS12-3 (INFERENCE) | `application/pipeline.py:145`, `api/execution/pipeline.py:130` | Confirm first that uploaded text reaches no prompt outside Prism. If confirmed, wire `_build_attachment_context` into `_seed_state` as audit 2 DAT-2 intended. The text enters at user-message position and passes through `sanitize_for_prompt`. | A run with an attachment has the wrapped attachment text in the phase prompt. |
| WS3-4, WS3-2 (rest) | `infrastructure/translation/composite.py:61-88`, `llm_translator.py:48` | Build `LLMTranslator(router)` per call from the run's router. Keep only the DeepL client as a singleton. Return the call cost from the translator and add it to the run total. Reach today is the CLI and headless path only. | Run B's translation uses run B's router. A stub cost per translation call appears in `state.total_cost_usd`. |
| WS2-10, WS2-11 (Nice to have, runner open) | `flows/runner.py` | Stop clearing `phase_tokens` on a quality retry, or compute totals from `detailed_token_usage`. Reset phase state before an error retry. Pop hints in a `finally`. | Totals after a quality retry include the first attempt. |

**Phase 5 outcome (2026-12-01, on branch `audit8-phase5-pipeline`, not committed).**

- **WS2-1**: the generating phase and Synthesis are `critical=True` in every flow in `cognitive.py`, `dialectical.py` and `article.py` (legacy and adapter lists), and Synthesis in `iterative_critique.py`. Deviation: no "no upstream output" guard in `finalize_solution`. The only runtime record of which phases ran, `phase_durations`, is written by the `WorkflowRunner` alone, and the CLI runs with `WORKFLOW_RUNNER_ENABLED` off, so the guard would be wrong on one of the two paths. A structural test takes its place: every flow registered in `WorkflowFactory` must have a critical phase, so a flow added later fails CI rather than repeating the bug. The IC debate loop stays non-critical, so a timeout keeps the finished rounds (commit 088c7e02); IC Synthesis now raises `PhaseError` when no round finished.
- **WS2-2**: `scope` is assigned before the policy is built. With `STAKES_POLICY_MODE=active`, a high-stakes problem now gets its scope and the missing-facts questions.
- **WS2-8**: `coerce_list` for insights and open questions; a non-string `core_solution` falls through to the prose rebuild.
- **WS2-3**: stress-test entries are parsed one at a time. A malformed entry is skipped and logged; `survival_rate` goes through `safe_float(..., 0, 1)`.
- **WS2-4**: `flaws_identified` keeps dicts only; `check_convergence` compares `str(flaw)`.
- **WS2-7**: `safe_float` and `coerce_list` throughout the jury parse. A list where a dict belongs (`critic_reliability`, `bias_analysis`) becomes `{}`. The ranking is the weighted mean. The private `_safe_float` import from `iterative_critique_phases` is gone.
- **WS2-5**: deviation. The CLI resume cannot skip completed phases, for the same reason as WS2-1. It now starts a fresh run with the saved problem instead of seeding the saved state, which doubled every list.
- **WS2-6**: `FinalSolution` is rebuilt with `layout_hints`, `verification_audit`, `evidence` (`EvidenceBundle.from_dict`), `scope` and `reliability`. The wrong-dict branch no longer writes to `data`.
- **WS3-4, WS3-2**: only the DeepL client is cached; the LLM translator is built per call from the run's router. `TranslationResult.cost_usd` carries the LLM call's cost, and `ReasonerPipeline` adds it to `state.total_cost_usd` on translate-in, the enhanced translate and translate-out. Known limit: that cost is added after the executor's per-run spend-cap check, so translation alone never halts a run. DeepL spend is not counted; it is billed per character, outside the LLM meter.
- **WS12-3**: CONFIRMED, then fixed. Before: `_build_attachment_context` had no caller and nothing set `state.attachments`, so uploaded text reached no prompt. The mixin cleanup (c7f3104f) had dropped the run-level injection, and 9fd696f3 restored the builder but not its call. Now `_seed_state` copies `req.attachments` into `state.attachments`. `ReasonerPipeline._attach_files` appends the built block to `problem` and `enhanced_problem`. It runs from `run()` after translate-in and enhancement and before Fusion, which is where the block was before c7f3104f. The web driver also calls it after `_enhance_prompt`, because that driver runs the `WorkflowRunner` itself and never calls `run()`. It does nothing when the block is already there, so a seeded state is not appended twice. The stakes checks in `synthesis_phase` read only the question (`_question`), so an attached medical paper does not make a formatting request high-stakes. Every phase prompt then carries the file text: neutralized, wrapped as external content, and inside the user-input block. `to_context_dict` removes that block from its copy of the problem (`ATTACHMENT_BLOCK_START`) and keeps its own clean `attachments` list. Synthesis wraps that whole dict, so the file is sent once and without `[delimiter removed]` noise. Neuro learns from `req.problem`, so uploads never reach memory. Token cost: each attachment is capped at `TRUNCATION.LARGE_CONTENT` (16 000 characters) and is now paid on every phase call, as it was before c7f3104f. `DOCUMENT_SEMANTIC_RETRIEVAL_ENABLED` swaps the full text for the top 5 excerpts.
- **WS2-10, WS2-11**: done 2026-12-03 (backlog PR A). `reset_phase_state` keeps `phase_tokens`, so a retried phase still reports what the first attempt spent. An error retry resets phase state before trying again. The quality hint is popped on every exit, and a phase timeout ends the phase without retrying (`_PhaseTimeout`).
- Tests: `tests/test_audit8_pipeline_correctness.py`, 46 tests, all failing on the pre-fix source, plus a web-driver test in `tests/test_phase_quality_gate.py` checking that the upload is attached before the first phase runs. Full non-live lane after the review fixes: 6706 passed, 8 failed, 1 collection error. None is in this phase's code:
  - The MCP tests need a newer `mcp` package than the local one.
  - `test_admin_stats_authorized` fails the same way on main.
  - `test_old_env_var_still_enables_anonymous_runs` needs the package installed for its subprocess.
  - Three timing tests pass when run alone: the Valkey breaker, the verified-token cache expiry, and the completion-event duration.
- Gates: ruff 2028 → 2027, silent-failure 91 → 90, bandit 90 → 89 (the swallowed `except` in `composite.py` is gone). import-linter: both contracts kept.

---

## Phase 6 — Architecture ratchets

Owns `.importlinter`, `tests/architecture/*`, `presets.py`, `domain/preset_core.py`,
`core/search.py`, `core/observability/phase_span.py`, `domain/pipeline_state.py`,
`phases/_universal.py`, `application/handlers/handlers.py`, `.github/workflows/pr-architecture.yml`.

Rule for this phase: the declared contract-2 count never goes above 52, the number it
opened at. Hidden edges are removed, not declared, wherever a port exists.

| ID | Files | Fix and placement | Test |
|----|-------|-------------------|------|
| WS1-3 | `.importlinter` contract 2; `flows/prism_research.py:375`, `flows/search_phases.py:338`, `pipeline.py:55`, `event_bus/bus.py:344` | Add the root shims (`reasoner.clients`, `scraper`, `token_cache`, `metrics`, `presets`, `llm`) to contract 2's `forbidden_modules`. Then remove the four real edges: metrics through the existing metrics port, the token cache through the shared-cache port the lifespan already injects, the scraper through a port in `core/ports` (check first whether one exists). An edge that cannot be inverted here is declared with a retirement note, and the total stays at or below 52. | `lint-imports` passes with the shims forbidden. `count_importlinter_exceptions.py` reports the honest number. |
| WS1-4 | `core/search.py:35-40, 258-264`, `phase_span.py:67-69`, `search_service.py` | A search-client factory hook in `core/ports`, filled in the lifespan, with the same shape as `model_registry_port`. A tracing hook in `core/ports`, filled by the Langfuse adapter (or removed with it under D6). Delete `_get_discovery_module` and the module `__getattr__`. Extend the AST test to flag `importlib.import_module("reasoner.<outer layer>...")` in inner layers. | The new AST rule fails on the old code and passes on the new. |
| WS1-5 | `pipeline_state.py:680-691`, `phases/_universal.py:165`, `pipeline_service.py`, `tests/architecture/test_layer_boundaries.py` | Move the `to_context_dict` body into `phases/`. The application service delegates down to it. Delete the domain method. Add `application` to `FORBIDDEN_IMPORTS["domain"]`, and make the test see function-level imports for this rule. | The AST test fails on the old domain import and passes after. |
| WS1-1 | `presets.py:25`, `preset_core.py:310-340`, `main.py:70` | Build presets lazily, so the registry port is read at call time. Then retire the `preset_core -> core.ports.model_registry_port` exception. | `main.py --list-presets` with no keys reports missing keys for the presets that need them. Today 98 of 102 print "All set". |
| WS1-9 | `handlers.py:377-402, 497, 538`, `api/__init__.py:795`, `infrastructure/websocket/manager.py:641` | A `RunCancellationPort` in `core/ports`, filled by `infrastructure/redis/run_state`. The Stop handler uses it. `/api/stop` and the WebSocket stop message go through `handle_command(StopPipelineCommand)` after their own ownership check, so `user_stopped` is recorded on the real path. Delete `GetHistoryQueryHandler` if it still has no caller. | Stopping a run through the HTTP route records `user_stopped` once. The handler no longer imports `reasoner.api`. |
| WS1-6 | `.importlinter`, `tests/architecture`, `pr-architecture.yml`, `scripts/ci-local.sh` | Delete the 7 stale ignore lines and the 2 stale allowlist entries. Lower `--max 46` to the live count. Check on the CI toolchain first: the file says some edges match on one operating system only. | `lint-imports` shows no unmatched-ignore warnings on CI. |
| WS1-7 | `.importlinter` contract 2 | Group the remaining lines under comment headers by the port that retires them, each with its owning plan item. | A test that every contract-2 line sits under a retirement header. |
| WS1-11, WS10-10 | `requirements-dev.txt`, `pr-architecture.yml`, `scripts/ci-local.sh` | One pin for `import-linter` and `grimp`, in `requirements-dev.txt`. CI installs from it. Correct the comment that blames the warnings on Windows. | Local and CI use the same versions. |

Not in this phase: WS1-8 (move six ports to `core/ports`, which retires 11 contract-1
exceptions) and WS1-10 (one `wire_ports` for the three entry points). Both are Nice to have
and touch many adapters. They are the first items of the next architecture plan.

**Phase 6 outcome (2026-12-01, on branch `audit8-phase6-architecture`, not committed).**

- **WS1-6, WS1-11/WS10-10**: the seven contract-1 lines, and the `server_check -> api` line, matched nothing under either 2.12/3.14 or 2.17/3.20, on either Linux or Windows. They were stale entries, not a platform effect. They are deleted, and both contracts now use `unmatched_ignore_imports_alerting = error`. `import-linter==2.17` and `grimp==3.20` are pinned once, in `requirements-dev.txt`; `pr-architecture.yml` and `ci-local.sh` install from it.
- **WS1-5**: `to_context_dict` moved into `phases/_context.py`. `PipelineService.to_context_dict` delegates down to it. `PipelineState.to_context_dict`, `to_dict` and `_from_dict` are gone (callers use `PipelineSerializationService`). `FORBIDDEN_IMPORTS["domain"]` now includes `reasoner.application`. Plan mismatch: the AST test already saw function-level imports, because it uses `ast.walk`. What it missed was `importlib.import_module("...")` literals, and it sees those now (`test_hidden_edges_are_seen`). The move put a raw web `snippet` under `tests/test_prompt_trust_boundaries.py`'s scan. It is allowlisted with its reason: `synthesis_prompt()` wraps the whole dict.
- **WS1-4**: `core/ports/tracing_port.py` is filled by the Langfuse subscriber, and `reset_langfuse()` clears it. `core/ports/search_port.py` gained a search-client factory hook. `core/search.py`'s lazy discovery re-exports are gone.
- **WS1-1**: the key derivation left the domain. `presets.required_env_vars()` / `missing_keys()` read the registry port at call time, and `main.py` injects the port before `--list-presets`. This replaces the plan's "build presets lazily": construction never needed the port, only the key check did. Test: `--list-presets` with the port unset and no keys reports `OPENROUTER_API_KEY` missing. `print_presets_summary` also stopped closing `sys.stdout`'s buffer, which its unflushed `TextIOWrapper` did on collection. The western twins regenerate with declared keys only, like their base presets.
- **WS1-3**: the root shims `clients`, `llm`, `metrics`, `scraper` and `token_cache` are forbidden in contract 2. `presets` is not among them. Plan mismatch: `presets.py` is not a pure shim. Its one infrastructure import (`build_custom_router`) moved into `PresetService.build_router` instead. Real edges removed:
  - The dead-letter metric now goes through `metrics_port.count_dead_letter`.
  - The scraper goes through the new `core/ports/scraper_port.py`, injected by the api lifespan, `main.py`, `headless.py` and `conftest`.
  - The token cache is built by `infrastructure/llm/executor.pipeline_token_cache()`. Plan mismatch: it does not fit `SharedCachePort`, which has a different get/set contract.
- **WS1-9**: `core/ports/run_cancellation_port.py` is filled by `infrastructure/redis/run_state` on import. The Stop handler uses it and no longer imports `reasoner.api`. The pipeline executor default (an `importlib` reach into `api.execution`) is gone: `streaming.py` and `get_architecture_components()` pass the executor in.
  - `/api/stop`, the admin global stop and the WebSocket stop all go through `api.stop_run` → `StopPipelineCommand`, after their own ownership checks. Infrastructure may not import the handlers, so the WebSocket route passes `stop_run` into `websocket_endpoint`.
  - Recording `user_stopped` is best-effort: a store outage logs a warning, and `stop_run` falls back to a direct cancel if the registry cannot be built.
  - `GetHistoryQueryHandler` and `GetHistoryQuery` had no caller and are deleted, which also closes WS2-12's dead handler.
  - Test: an HTTP stop records exactly one `user_stopped` event.
- **WS1-7**: all 50 contract-2 lines sit under a `# retire:` header naming the port (existing or new) and an owner. Most owners are the next architecture plan; the event-bus subscribers belong to WS1-10. Enforced by `tests/architecture/test_importlinter_retirement_headers.py`.
- Counts: contract 1 46 → 35 (`--max 35`), contract 2 unchanged at 50 with five more modules forbidden (the shim edges were removed, not declared), ruff 2027 → 2025, silent-failure 90 → 89. mypy stays at 423: local shows 382, but CI sets that number. Vulture was not run locally (not installed); this phase only deletes code.
- Full non-live lane after the review fixes: 6715 passed, 4 failed, 1 collection error, none in this phase's code. Three MCP tests and `test_mcp_tools.py` need `mcp<2`; the local package is 2.x. `test_admin_stats_authorized` fails for the reason below; it passes on a clean HEAD checkout.
- Not fixed, found in review: the stdio MCP entry (`mcp_server.py`) runs no lifespan, so no port is injected there. The registry port was already missing; search and the scraper are now missing too. This belongs to WS1-10. `test_admin_stats_authorized` reads the persistent `src/reasoner/feedback.db`, so a checkout whose rows are older than 7 days fails it (pre-existing).

---

## Phase 7a — Deploy and runtime

Owns `docker-compose*.yml`, `docker-entrypoint.sh`, `Caddyfile.prod`, `DEPLOY.md`,
`api/metrics.py` (after Phase 0), `api/routes/health.py`, `core/logging_utils.py`,
`migrations/alembic/env.py`. Starts by finishing PR #200.

| ID | Files | Fix and placement | Test |
|----|-------|-------------------|------|
| WS8-3 Must, K12 (not re-read independently) | PR #200: `Caddyfile.prod`, `docs/DEPLOY_ORACLE.md`, `DEPLOY.md:112-154` | Confirm the redirect loop with `caddy adapt` and one request. Bring PR #200 up to date with main and add: the missing boot variables, a smoke test that checks `.status` and not only HTTP 200, backup and rollback steps, the `stop_grace_period`, a second look at the iptables step, a Linux-only note. Stop telling operators to `mv` tracked files. Then merge it. | `caddy validate` on the file in CI. One HTTPS request through a local Caddy returns the app, not a redirect to itself. |
| WS5-1 Must, WS8-10 (limits VERIFIED, out-of-memory INFERENCE) | `docker-compose.yml:100, 137-144`, `docker-entrypoint.sh`, `.env.example` | Per D8, after measuring. One memory budget, with the worker count, the container limit and `MEMORY_LIMIT_MB` derived from it. Compose must not override `.env` `UVICORN_WORKERS` silently. | A test that parses compose and asserts `workers x per-worker budget + headroom <= container limit`. |
| WS5-3 Must (not re-read independently) | `api/metrics.py:26-33`, `metrics.py`, `docker-entrypoint.sh`, gunicorn config | Confirm first. Then `prometheus_client` multiprocess mode: `PROMETHEUS_MULTIPROC_DIR` on tmpfs, cleared at start; a `MultiProcessCollector` registry in the endpoint; a `child_exit` hook; `multiprocess_mode` on every Gauge. | Two worker processes each raise a counter; one scrape returns the sum. |
| WS5-4, WS8-6 | `docker-compose.yml` backend service | `stop_grace_period: 11m`, documented in the update steps. | The compose test asserts the grace period is at least the gunicorn graceful timeout. |
| WS8-4 | `api/routes/health.py:22-32`, `health_service.py:150-155`, `Dockerfile:75-76` | Keep `/api/health` as cheap liveness. Add `/api/ready`, which returns 503 when the health service reports unhealthy. Point the container healthcheck and the deploy smoke test at it. | `/api/ready` returns 503 when a dependency probe fails and 200 otherwise. |
| WS8-5, K11 | `core/settings.py:660-715`, `api/__init__.py:150-165`, `migrations/alembic/env.py:14-18`, `DEPLOY.md:47-87` | One `validate_production_settings()` that collects every missing or too-short value and raises once with the full list. Alembic refuses to default to localhost in production. Document every variable required at boot. | Production mode with three variables missing raises one error naming all three. |
| WS6-6 (INFERENCE) | `docker-compose.yml` valkey service | Confirm with `CONFIG GET` first. Then `--appendonly yes --appendfsync everysec --maxmemory <n> --maxmemory-policy noeviction` and a larger container limit. Document how the spend counters are rebuilt after a loss. | The compose test asserts the flags. |
| WS5-7 (compose half) | `docker-compose.yml` postgres service | `max_connections` sized for workers x pool with headroom, or PgBouncer. | Covered by the Phase 3 startup check. |
| WS8-11 | `docker-compose.observability.yml:24-25, 53-54` | Bind Prometheus and Alertmanager to `127.0.0.1`. | The compose test asserts no `0.0.0.0` publish on those ports. |
| WS8-12 | `core/logging_utils.py:487`, the app factory, `DEPLOY.md:363-420` | Call `configure_logging(settings.LOG_LEVEL, json_output=...)` once in the app factory. Fix the three diagnostic commands. | `LOG_LEVEL=WARNING` hides an INFO line. |
| WS8-9, WS6-12, WS11-15 | `DEPLOY.md` | A Rollback section: image tags, back up before `up`, restore order, the expand-only migration rule; rollback is by restore, not `downgrade base`. The full backup set: Postgres, `history/`, `uploads/`, the Neuro directory, the encryption and blind-index keys, Valkey `/data`. The three missing services. Valkey, not Redis. Correct the stale paths. | A doc test that every compose service name appears in `DEPLOY.md`. |

Not checked by the audit and still open after this phase: a full five-service `compose up`,
a live Caddy certificate, drain under a live run. Do the first and the third here if Docker
is available, and record the result in the PR body.

**Phase 7a outcome (2026-12-01, branch `audit8-phase7a-ops`).**

- **WS8-3**: PR #200 is cherry-picked as `e3a36c0b` and finished on top of it.
  - Done in this phase: the boot-variable table, a smoke test on `/api/ready` with `jq -e '.status == "healthy"'`, Backups and Rollback sections, the `stop_grace_period` text, an iptables step that inserts above the REJECT rule (computed, not position 6), a Linux-only note, and a gitignored `docker-compose.override.yml` instead of `mv`.
  - `scripts/caddy_smoke.sh` runs `caddy validate`, fails on any 30x in `caddy adapt`, then sends HTTPS requests through a local Caddy with a stub upstream. It passes on the current `Caddyfile.prod` and fails on the old redirect file.
  - The script runs in a new `caddy` job in `test.yml` and in `ci-local.sh deploy`.
- **WS5-1 (D8)**: one memory budget, `UVICORN_WORKERS x MEMORY_LIMIT_MB + 160 MiB <= container limit`: base 3 x 288 + 160 = 1024 MiB, Oracle 3 x 960 + 160 = 3040 MiB. `docker-entrypoint.sh` refuses to start when the cgroup limit cannot hold it (drill: `MEMORY_LIMIT_MB=1024` refused with the arithmetic). Compose no longer pins the worker count. Measured idle: about 135 MB RSS per worker, 36 MB arbiter, 352 MiB for the container at 3 workers. The peak during a run was not measured (billed). The memory alerts use 224/288. `.env.example` leaves the three variables commented out: a value in `.env` overrides every compose default, and a copied `.env.example` held the Oracle deploy at 288 MB per worker (found in review).
- **WS5-3**: multiprocess `prometheus_client` with `PROMETHEUS_MULTIPROC_DIR` on a tmpfs cleared by the entrypoint, a `MultiProcessCollector` registry per scrape, `gunicorn.conf.py` `child_exit` calling `mark_process_dead`, and a mode on all ten Gauges. Drill: one scrape returned the counters summed over the 3 workers and `liveall` gauges per pid.
- **WS5-4/WS8-6**: `stop_grace_period: 11m` (drill: `StopTimeout` 660; an idle `stop` took 1 s, all three workers logged a clean shutdown).
- **WS8-4**: `/api/ready` returns 503 only when a dependency probe reports an error; the Dockerfile healthcheck and both runbooks use it. `/api/health` is unchanged.
- **WS8-5**: `production_settings_problems()` / `validate_production_settings()` collect every problem and raise once. Beyond the old checks they now cover `NEURO_INTERNAL_KEY`, the Langfuse pair, `ENCRYPTION_KEY`, `BLIND_INDEX_KEY` and memory-mode limiter/breaker with more than one worker; the separate Langfuse raise in `api/__init__` is gone. Alembic refuses the localhost default in production.
- **WS6-6**: Valkey runs with AOF (`everysec`), `maxmemory 192mb`, `noeviction`, container limit 512M (drill: a key survived a Valkey restart; `CONFIG GET` confirmed both settings). Plan mismatch: the monthly spend counters cannot be rebuilt after a loss. `PostgresQuotaRepository.log_query` has no caller, so `query_log` is empty. DEPLOY.md says so instead of describing a rebuild.
- **WS5-7**: Postgres `max_connections` comes from `POSTGRES_MAX_CONNECTIONS` (default 100); a test checks it covers workers x pool with headroom.
- **WS8-11**: Prometheus and Alertmanager publish on `127.0.0.1` only.
- **WS8-12**: `configure_logging(settings.LOG_LEVEL, json_output=settings.LOG_JSON)` runs in the app factory. Under gunicorn the root logger was unconfigured and INFO lines were lost. The diagnostic commands use Python against `/app/history/errors.db` and read `/api/metrics` from inside the container.
- **WS8-9/WS6-12/WS11-15**: DEPLOY.md has service tables for every compose service, plus Prometheus and Alertmanager; Valkey not Redis; the full backup set; image tags before `up`; the expand-only rule; rollback by restore.
- **Five-service drill** (`-p reasoner7a`, dummy secrets, no repo bind mounts). The stack did not boot from main, and six defects were fixed before it did:
  1. CRLF line endings in files rewritten on Windows. The image's entrypoint failed with `no such file or directory`. The working copy is LF again; git had normalised the committed content all along.
  2. postgres and valkey raced cert-generator on a fresh `internal_certs` volume. They now `depends_on` it completing.
  3. `frontend.key` was root-owned 0600, but `https-server.js` reads it as `node` (uid 1000). The compose comment said the key was never read. cert-generator now chowns it.
  4. Docker sets `HOSTNAME` to the container id. Next standalone bound the container IP while the TLS wrapper proxied to localhost, so every request returned 502. `https-server.js` pins both to 127.0.0.1.
  5. Compose never passed `CSRF_SECRET` or `NEURO_INTERNAL_KEY` to the frontend, so every page returned 500. Both now come from the same `.env` as the backend's.
  6. The backend's `rediss://` URL had neither the internal CA nor a client certificate (Valkey checks one by default). Every TLS handshake failed, and with `RATE_LIMITER_MODE=redis` the lifespan refused to start. The URL now carries `ssl_ca_certs`, `ssl_certfile` and `ssl_keyfile`.
  - Found in the drill, introduced in this phase: after a container *restart* Docker remounted the metrics tmpfs root 0755. Every worker died writing its first metric file; the error was swallowed and then surfaced as `DuplicateTimeseries`. The tmpfs now mounts with `uid=10001,gid=10001,mode=0700`. Drill: a restart came back healthy.
  - End state: all five services healthy, `/` through Caddy 200, `/api/ready` `healthy` with postgres and valkey `ok`. `tests/test_deploy_runtime.py::test_compose_wiring_found_by_the_drill` pins the fixes.
- Counts: ruff 2025, silent-failure 89, bandit pass, mypy 382 (CI sets 423), contract 1 35, contract 2 50; all unchanged.
- Full non-live lane: 6746 passed, 7 failed, 1 collection error. None of the failures are in this phase's code:
  - The four MCP and `feedback.db` failures are the pre-existing ones from Phase 6.
  - `test_old_env_var_still_enables_anonymous_runs` ×3 spawns `python -c "from reasoner..."` with no `PYTHONPATH`, so it needs `reasoner` installed. This interpreter no longer has it; with `PYTHONPATH=src` all three pass.
  - One run of the python gate hung after an xdist worker crashed (`gw11 node down`). A rerun with `-n 8 --timeout=300` did not reproduce it.
- Not done: drain under a live run (billed, not approved); a live Caddy certificate. The map skills are updated by hand, but `check_skill_maps.py --update` was not run, because nine maps carry older drift unrelated to this phase.

---

## Phase 7b — Image build and supply chain

Owns `Dockerfile`, `.dockerignore`, `ui-next/.dockerignore`,
`infrastructure/execution/sandbox_worker/Dockerfile`, `scripts/pin_base_images.sh`,
`.github/workflows/security.yml`, `sdk/typescript/package.json`.

| ID | Files | Fix and placement | Test |
|----|-------|-------------------|------|
| WS10-1 | `Dockerfile:16`, CI test lanes | Install `requirements.lock.txt` with `--require-hashes` in the image. CI test lanes install the same lock plus the dev layer. | The image-smoke job below. |
| WS10-7, WS8-8 | Workflows, `Dockerfile:2, 19` | Per D12. A required `image-smoke` job: build the backend and sandbox images, start the backend against a Postgres service, and assert `/api/ready` reports healthy. Run it on PRs that touch a Dockerfile, the requirements or compose. | The job itself. It would have caught WS8-1 and WS10-4. |
| WS8-7 | `.dockerignore`, `ui-next/.dockerignore` | Ignore `**/*.db`, `*.db-wal`, `*.sqlite*`, `.upload_*`. Add the missing `ui-next` ignore file. | The image-smoke job asserts no `*.db` file under `/app/src`. |
| WS10-3 | Sandbox worker `Dockerfile:15-19`, a new `requirements-sandbox-worker.txt` | Build the worker from a pinned file with the same ranges as the root. Add it to pip-audit and Dependabot. | pip-audit covers the file and is clean. |
| WS10-5, WS10-9, WS10-13 | `.github/dependabot.yml`, `security.yml:45-94`, `sdk/typescript/package.json` | Dependabot entries for `sdk/typescript`, compose images and the sandbox file. `sdk/typescript` joins the npm audit step. Bump vitest there. Remove the stale picomatch ignore after checking the live advisory. | The audit step passes on `sdk/typescript`. |
| WS10-6 | `requirements.lock` (tracked, unused) | `git rm`, and remove the references in the ops map and docs. | Nothing references the file (grep in CI). |
| WS10-8 | `scripts/pin_base_images.sh`, the Dockerfiles, compose | Make the script read tags from the files instead of a fixed list. Run it. Dependabot's docker ecosystem keeps the digests fresh. | A test that every `FROM` line and every compose `image:` carries a digest. |

**Phase 7b outcome (2026-12-01, branch `audit8-phase7b-supply-chain`).**

- **D12**: `test.yml` runs on 3.15, the images' Python. `coverage.yml`, which already runs the full non-live suite, is the 3.12 floor job and resolves `requirements.txt`'s ranges there. The lock is regenerated under 3.15 in `python:3.15-slim`: same pins, and `anyio` no longer pulls `typing-extensions`. `security.yml`'s Python job and `lockfile-freshness` use 3.15.
- **WS10-1**: the backend image installs `requirements.lock.txt` with `--require-hashes`. The three `test.yml` lanes that install Python deps install the lock first, then the dev layer, whose `-r requirements.txt` is already satisfied.
- **WS10-7/WS8-8**: new `image-smoke` job in `test.yml`. It builds the backend and sandbox-worker images and checks the backend image holds no `*.db` or `*.sqlite*` file. It also imports the worker app, then boots the backend against a Postgres service and requires `/api/ready` healthy with postgres ok. The job always reports, so it can be made required. It only builds when the change touches a Dockerfile, a requirements file, compose, the entrypoint, `gunicorn.conf.py`, `asgi.py`, Alembic or the worker. Making it a required check is a branch-protection setting, left to the owner.
  - Found while testing it: the image keeps `src/` read-only, so it boots only with compose's data paths (`FEEDBACK_DB_PATH` and the others under `/app/history`). A local build had booted without them only because a stray `src/reasoner/feedback.db` was baked in. The job reads those paths from compose so the two cannot drift.
- **WS8-7**: `.dockerignore` excludes `**/*.db`, `-wal`, `-shm`, `**/*.sqlite*` and `**/.upload_*`. New `ui-next/.dockerignore`: the frontend build ran `COPY . .` over the host's `node_modules`, `.next` and `.env.local` (which holds `CSRF_SECRET`).
- **WS10-3**: `requirements-sandbox-worker.txt` at the root, at the root's ranges. The worker had installed `fastapi<0.117` beside an API on 0.162. pip-audit covers it, and so does Dependabot's root pip entry, which reads every requirements file in `/`.
- **WS10-5/WS10-9/WS10-13**: Dependabot gains `npm` for `/sdk/typescript` and `docker-compose` for `/`. The npm audit step gates both `ui-next` and `sdk/typescript`. The SDK moves to vitest 5.1.2: its audit had 2 critical and 2 high findings, now 0, and its 65 tests pass with tsc clean. The picomatch ignore is gone: GHSA-fc5q-39xc-vjpf was withdrawn on 2026-11-18, and `ui-next` has no high or critical finding without it.
- **WS10-6**: `requirements.lock` (uv, installed by nothing) is removed, and the ops map now names `requirements.lock.txt`.
- **WS10-8**: `scripts/pin_base_images.sh` reads every `FROM` and `image:` from the tracked files instead of a fixed list, which still named `python:3.12-slim`. All 10 references now carry digests, and a second run changes nothing. `caddy_smoke.sh` takes the Caddy image from compose.
- Tests: `tests/test_supply_chain.py`. The 17 test files that read CI, Docker or requirements files pass: 330 passed, 5 skipped. Ruff stays at 2025.
- Local checks: both images build; the backend smoke boots against Postgres 16 with migrations to head and `/api/ready` healthy; the Caddy smoke passes on the pinned image.
- Review follow-up (same PR): the sandbox worker now installs `requirements-sandbox-worker.lock.txt` with `--require-hashes`. Its input names packages only, constrained by `requirements.lock.txt`, so the worker runs the API's exact versions and Dependabot has no range there to bump out of step; `lock_requirements.sh` and `lockfile-freshness` cover both locks. `image-smoke` now also builds on any `src/`, `main.py` or `start_all.py` change, and builds the frontend image when its Dockerfile, `.dockerignore`, package files, `https-server.js` or Next config change. The CI Postgres services are pinned by digest, and `pin_base_images.sh` covers workflows and runs on bash 3.2 and BSD sed. The 3.15 lane caught one real break: 3.15's base64 decoder accepts a malformed `BLIND_INDEX_KEY`, now decoded with `validate=True`. The 3.12 coverage floor passed.

---

## Phase 8 — Tests and CI gates

Owns `tests/**` (new files, and the files named below), `.github/workflows/coverage.yml`,
`integration-live.yml`, `quality.yml`, `.githooks/*`.

| ID | Files | Fix and placement | Test |
|----|-------|-------------------|------|
| WS7-3 | `test.yml:410` | Run the six Postgres integration files (30 tests) in the job that already has the service container. The job fails if the skip reason is "DSN not set". | The 30 tests run in CI. |
| WS7-5 | New route test for `api/routes/admin.py` | Parametrised over every `/api/admin/*` route: no key, wrong key, right key with a non-admin principal in production, right key with an admin. | The first three return 403; the last returns 200 with the service patched. |
| WS7-6 | `tests/test_api_auth_deps.py` | With enforcement on: a valid key is exempt; an unknown key-shaped value returns 403; a bad signature returns 403; a missing secret returns 500; an already-resolved api-key method is exempt. | Five tests. |
| WS7-7 | Renderer golden tests, `coverage.yml` | Golden-output tests for the 15 `_render_*.py` renderers. Then per-package floors a little below measured: `application:70 api:78 infrastructure:72`. Raise them as coverage rises. | The gate fails when a package drops below its floor. |
| WS7-10 | New tests | `EventBusReplayService`: list, replay, sidecar, the concurrent-replay lock. `notification_subscriber`, `scorecard_service`. `healing/`: test it, or list it under `[coverage:run] omit` with the reason, so the number is honest. | As listed. |
| WS7-4, WS7-11 | `tests/test_saas_auth_integration.py:124`, `tests/test_arch_risk_dead_letter.py` | Patch the run handler, or assert the first SSE frame and close. Inject a no-op sleeper and assert the exact retry count. | The suite loses about 190 s and both tests can fail. |
| WS7-12 | The files listed in `ws07.md` | Delete or rewrite the 7 dead tests. Make the article cost test assert. Turn the 92-skip generator-role test into a parametrisation over methods that have roles. | The skip count falls by about 20 and is recorded. |
| WS7-8, WS7-9 (Nice to have; they close K10) | `application/handlers/handlers.py:73, 146`, `tests/test_jev_router.py` | `time.perf_counter()` for durations. A fake clock or 1 s margins in the slow-JEV tests. | Both pass 20 times in a row under `-n 4`. |
| WS7-2 | `integration-live.yml` | Per D3. | The preflight step fails with a clear message on 401 or 402. |
| WS8-13, K6, K7 | `.githooks/*`, `quality.yml`, `test.yml:339-349`, `CONTRIBUTING.md` | Make vulture blocking and set its maximum to the measured value. Baseline Lighthouse and axe, then make them blocking, or record a dated waiver. Document `git config core.hooksPath .githooks` as the one-time setup step. | The gates fail on a planted regression. |

**Phase 8 outcome (2026-12-02, branch `audit8-phase8-tests`).**

- **WS7-3**: the `alembic-schema-contract` job runs every `tests/integration/*.py` that reads `REASONER_TEST_PG_DSN` (10 files, 51 tests), not only the schema contract. `REQUIRE_PG=1` makes `tests/conftest.py` fail the session if any of them skips for want of the DSN, the same mechanism as `REQUIRE_MCP`. On Linux (python:3.12-slim against Postgres) the set ran 51 passed on the second run; the first had one failure, `test_m2_dead_letter_not_marked_replayed_when_nothing_ran` timing out at 60 s while a pool from an earlier test retried a dropped `contract_*` database. It passed alone, after the schema contract, and in the full rerun, so it is a flake to watch in CI, not yet explained. On Windows the set hangs, as the schema-contract file did before this phase.
- **WS7-5**: `tests/test_admin_routes_guard.py` walks `admin.router.routes`. Each route returns 403 for no key, a wrong key, and the right key with a non-admin user in production. An admin with the key reaches the patched services. Removing the guard fails 4 tests.
- **WS7-6**: `TestCsrfApiKeyExemption` in `tests/test_api_auth_deps.py` covers the five cases and the 500 when verification raises.
- **WS7-7**: `tests/test_renderers_golden.py` with 16 goldens under `tests/golden/renderers/`; the renderers package is at 94%. The goldens caught literal `[bold]`/`[yellow]` text in the jury, socratic and cove renderers (`Text.append` does not parse markup) and a crash on a numeric analogical relevance score; all four are fixed. Floors in `coverage.yml`: application 80, api 78, infrastructure 72, against 83.2 / 82.3 / 76.1 measured (total 81.6%).
- **WS7-10**: tests for the dead-letter replay service (list, replay once, a failed publish stays unmarked, concurrent marks), the notification subscriber and the scorecard service. `healing/` is omitted from coverage with the reason. The coverage settings moved to `pyproject.toml`: coverage.py never read the `[coverage:*]` sections in `pytest.ini`.
- **WS7-4, WS7-11**: the SaaS auth stream test stubs the run (124 s to about 7 s). The dead-letter test records the sleeps and asserts 20 failures, the 1/2/4 s backoff and 5 dead letters (72 s to 0.04 s).
- **WS7-12**: removed `test_api_gate.py`, `test_multilingual_article_detection.py` and the two removed-mixin classes. The article cost test asserts, using the registry-aware price resolver (both presets used to price at `_default`). The bloc-diversity tests parametrise over the presets each invariant applies to (108 skips gone). The app state-machine test checks observe-mode machines too (8 skips gone). Two preflight tests added. Full non-live suite: 27 skips.
- **WS7-8, WS7-9**: `perf_counter` for handler durations. The slow-JEV tests use 1 s margins; mutating the JEV reserve out of the gate budget fails the test. The JEV and completion-contract tests passed 20 runs of 20 under `-n 4`.
- **WS7-2**: `integration-live.yml` makes a 1-token call first and stops with a clear message on 401 or 402. Not dispatched.
- **WS8-13, K6, K7**: vulture is blocking in `test.yml` and `ci-local.sh` at 288. While advisory it sat at 372 and, being two-sided, failed every run unseen. A planted dead function makes it fail. The quality job's dev server had no `CSRF_SECRET`, so axe and Lighthouse audited a 500 page and passed only through `continue-on-error`. The job now generates a throwaway secret. Axe is blocking (2 passed locally, zero violations on `/`). Lighthouse keeps a dated waiver (review by 2027-03-01) because it audits `next dev`. `CONTRIBUTING.md` gives `git config core.hooksPath .githooks` as a required setup step.
- Ratchets: ruff 2024 (the duplicate dict key removed), silent-failure 89, bandit 88, import contracts kept.

---

## Phase 9 — UI

Owns `ui-next/**` and `scripts/update_mindmap_meta.py` (capabilities part). No styling
change beyond the tokens named below.

| ID | Files | Fix and placement | Test |
|----|-------|-------------------|------|
| WS9-1 Must (VERIFIED) | `app/pricing`, `privacy`, `terms`, `cookies`, `security`, `subprocessors`, `components/layout/UpgradeModal.tsx` | Per D1: fill from your answers. Until then a vitest that counts `INPUT REQUIRED` in the app and only lets the count fall, and `noindex` on the affected routes. | The count test. |
| WS9-2 | `components/layout/CommandPalette.tsx:109-155` | Use the native `<dialog>` with `showModal()`, as `ShortcutModal.tsx` does. Handle Enter in the input's `onKeyDown` only. Guard the empty list. `role="listbox"` with `aria-activedescendant`. Replace `z-[400]` with a token while the file is open (WS9-13). | Enter on a focused item runs that item. Tab stays inside the dialog. Escape returns focus to the opener. |
| WS9-3 | `app/chat/page.tsx:729-978`, `hooks/usePipelineStream.ts` | Save the partial conversation, with its errors and the run id, on `phase_complete` (throttled) and in `finally`. The same `saveConversation` call; no new module. | An errored and a stopped run are both in history after a reload. |
| WS9-4 (INFERENCE) | `lib/sse-reader.ts:41-44`, `hooks/usePipelineStream.ts:77-84` | Cancel the reader when the loop exits by exception. Abort the controller before rethrowing. | A throwing handler leads to an aborted fetch. |
| WS9-5 | `lib/api-proxy.ts:57`, the hand-written routes, `lib/security-server.ts:310` | One `AbortSignal.any([req.signal, AbortSignal.timeout(N)])` in `proxyJson`. Move the hand-written routes onto it. Map `TimeoutError` to 504. | An upstream that never answers gives 504 within N. |
| WS9-6 (INFERENCE) | `app/chat/page.tsx:862`, `hooks/useConversationHistory.ts`, `lib/db.ts` | On a save failure, one info message that the conversation could not be saved on this device. On `QuotaExceededError`, offer to clear history. | A rejected save shows the message. |
| WS9-9, WS11-1 | `lib/schema.ts:50-51`, `lib/docs.ts`, `lib/site.ts`, `capabilities.generated.ts`, `scripts/update_mindmap_meta.py:553-660`, `tests/test_site_capabilities_sync.py` | Per D9: feed the count of distinct preset methods into the generator. Derive `schema.ts` and the docs text from `CAPABILITIES`. Fix the test that locks in 32. | The sync test asserts one count across all files. |
| WS9-8 | `e2e/a11y.spec.ts:4`, `spec/qa-report.md` | Extend `routes` to the 8 core routes. Write `spec/qa-report.md` from a real run. Phase 8 owns the `quality.yml` change. | The a11y suite passes on all 8 routes. |
| WS9-11 | `ui-next/next.config.ts` or `ui-next/AGENTS.md` | Stop `next dev` from rewriting a tracked file: commit Next's generated form, or turn the feature off. Check the option name in the installed Next docs first. | `git status` is clean after `npm run dev`. |
| WS4-5 (Nice to have) | `lib/security-server.ts:585-605` | Ignore `X-Real-IP` unless `TRUST_X_REAL_IP=true`. Phase 7a documents that Next must be reachable only from the proxy. | A spoofed header does not change the resolved client. |

**Phase 9 outcome (2026-12-02, branch `audit8-phase9-ui`).**

- **WS9-1** (D1 fallback): `lib/site.ts` lists the routes that still show `[INPUT REQUIRED]` (`PENDING_FACTS_PATHS`). Each sets `robots: PENDING_FACTS_ROBOTS` (`noindex, follow`), and `sitemap.ts` leaves them out. `lib/placeholders.test.ts` holds the count at exactly 22. It fails if a page with a placeholder is missing from the list, or a listed route has no `noindex`. The landing page keeps its one placeholder and stays indexed: it sits under an explicit "Unknown" label.
- **WS9-2**: `CommandPalette` is a native modal `<dialog>` (`showModal()`), like `ShortcutModal`. Only the search field handles ArrowUp, ArrowDown and Enter, and an empty list ignores them. The input is a `combobox` with `aria-activedescendant` over a `listbox`. The document key listener, `inert` and `z-[400]` are gone, because the top layer needs no z-index. Each opening resets the search during render, not in an effect. The unit tests run under a jsdom `showModal` stub in `test/setup.ts`. The new `e2e/command-palette.spec.ts` checks the real browser: Tab never reaches the page behind the dialog, and Escape closes it. It runs in the blocking `quality.yml` step.
- **WS9-3**: `chat/page.tsx` saves the run through one `persistRun()`, which keeps the same record id each time:
  - every 2 s while phases arrive;
  - once more in `finally`, so a stopped or failed run is kept too.

  The saved errors include fatal `error` events, the stop notice and connection errors. The record stores the run id. The `done` handler no longer saves on its own.
- **WS9-4**: `sse-reader.ts` cancels the stream when the loop exits by exception. `usePipelineStream` aborts its controller before rethrowing.
- **WS9-5**: `upstreamFetch(req, url, init, timeoutMs)` in `security-server.ts` passes `AbortSignal.any([req.signal, AbortSignal.timeout(N)])`, with N = 60 s by default.
  - It is used by `proxyJson` and the 28 hand-written non-streaming routes, which were moved onto the helper rather than rewritten as `proxyJson` calls: they differ in validation and response handling.
  - `agent/run/sync` waits 310 s (the backend's own limit is 300 s), `generate-image` 120 s and `health` 6 s.
  - The streaming routes (`run`, `run-followup`, `agent/run`, `resume-stream`) keep `req.signal` alone.
  - `proxyErrorResponse` maps `TimeoutError` to 504. It matches the error by name, because the `DOMException` class differs between Node and jsdom: the new test failed on `instanceof`.
- **WS9-6**: one `onSaveFailed` per run shows a single info message, and on `QuotaExceededError` offers to clear history (`saveFailureNotice` in `lib/conversation-history.ts`). The image path now uses it too. Its `await saveConversation` sat inside the image `try`, so a failed save replaced the finished image with an error.
- **WS9-8**: `e2e/a11y.spec.ts` covers `/`, `/chat`, `/pricing`, `/how-it-works`, `/docs`, `/capabilities`, `/login` and `/signup`. All 16 tests pass with zero axe violations. `spec/qa-report.md` records the run, its conditions and what it did not cover.
- **WS9-9, WS11-1** (D9): `update_mindmap_meta.py` now writes one method count, the distinct preset methods (25), into `capabilities.generated.ts`, both mindmaps and CLAUDE.md. `_count_methods()`, which counted the prompt modules in `phases/`, is deleted.
  - `schema.ts` and `docs.ts` read the method and model counts from `CAPABILITIES`.
  - The methods doc now describes all 25 methods. It gains short entries for Iterative Critique, Self-Refine, Article, Sub-agent, Cross-language and Image generation, taken from their phase modules and preset routing.
  - `test_one_method_count_everywhere` checks that the generated file, CLAUDE.md and the mindmaps agree. It also fails on a number typed next to "methods" or "N+ models" in site code; putting "19 reasoning methods" back in `schema.ts` makes it fail.
  - Phase 10 is not merged into this branch yet. When it is, the `methods:` line conflicts and is regenerated, still 25.
- **WS9-11**: the working `AGENTS.md` is Next 16.4.6's generated block. Next's guide (`02-guides/ai-agents.md`) says to commit that form, so it is committed. Playwright's `next dev` then left `AGENTS.md` unchanged.
- **WS4-5**: `resolveClientIp` falls back to `X-Real-IP` only when `TRUST_X_REAL_IP=true`, and still only after `TRUSTED_PROXIES` is set. A spoofed header behind a trusted proxy now resolves to `unknown`. The flag is documented in `DEPLOY.md` and `docs/ENVIRONMENT.md`.
- **Checks**: `tsc` 0 errors. vitest: 80 files, 486 tests. Lint: 0 errors and 25 warnings, none from this change. Playwright: 17 of 17.
- **Not covered**:
  - The WS9-3 and WS9-6 page wiring is pinned by source-pattern tests in `chat/page.patterns.test.ts`, not by a reload in a browser. A mutation that drops the `finally` save fails them.
  - Only the message text has a unit test.

---

## Phase 10 — Lean

Runs after every code phase, so deletions do not conflict with fixes. Before calling
anything unused, grep the whole tree, including tests, fixtures, config and string references.

| ID | Files | Fix | Check |
|----|-------|-----|-------|
| WS12-1 | `phases/vs_*.py`, `core/verbalized_sampling.py`, the verticals, 3 shims, `docs/VS.md` | Per D5. | The suite passes. `CLAUDE.md` no longer claims VS sub-phases. |
| WS12-2, WS2-9 | `flows/search_phases.py` (about 370 lines), their tests | Delete the three uncalled phases. Move the prompt-injection assertions to the live Prism scrape path, so the tests cover code that runs. | The injection tests fail if the live path loses its wrapping. |
| WS12-6 | `core/settings.py`, `.env.example`, `docs/ENVIRONMENT.md` | Delete the seven unread fields. `WATERMARK_INGRESS_INSPECT` is documented as a compliance switch and does nothing: wire it in or remove the claim. Ask before choosing, because it is a compliance statement. | No code reads a deleted name. |
| WS12-5 (dead part) | `application/services/serializers.py` | Delete the dead `_is_*` and `_ser_*` names and their re-exports (about 150 lines). | The serializer tests pass. |
| WS12-8 | Repo-root scratch files (about 4,500 lines) | `git rm`. Keep the `.gitignore` entries. | The files are gone. |
| WS10-11 | `requirements.txt`, the lock, `infrastructure/widgets/stocks.py` | Per D11. | The stocks widget test passes with one library. |
| WS12-15 | Vulture ratchet, the three `test_mixins_*` files | Set the vulture maximum to the measured value. Rename the test files that still say "mixins". | The ratchet matches the measurement on CI. |

Lower the ruff `--max` in this PR by the number of violations the deletions remove.

**Phase 10 outcome (2026-12-02, branch `audit8-phase10-lean`).** About 5,400 lines deleted across 88 files.

- **WS12-8**: 13 repo-root scratch files removed with `git rm` (pytest dumps, transcripts, `todo.*`, `plan_tmp.md`, `entities.json`, `check_config.py`, `article.md` and others). The `.gitignore` entries stay.
- **WS12-5**: the dead `_is_*` predicates and `_ser_0`, `_ser_1`, `_ser_1_5`, `_ser_writing_*` serializers are gone, with their re-exports in `api/serializers.py` and the unused import block in `api/__init__.py`.
- **WS12-2, WS2-9**: `run_context_vetting_phase`, `run_deep_read_phase` and `validate_evidence_coverage` deleted from `flows/search_phases.py`. The SEC-10 test now drives Prism's live scrape action into the synthesis prompt, with and without a forged end marker; an identity wrap fails both cases. Three settings only those phases read (`REASONER_DEEP_READ_LLM`, `TAVILY_EXTRACT_ENABLED`, `SEMANTIC_RERANK_VETTING`) went with them.
- **WS12-1 (D5)**: the VS stage library, its flags and profiles, the three verticals, the two root shims, the VS benchmarks and their tests are deleted. `core/vs_constants.py` stays: brainstorming and multi-perspective critique use it. `docs/VS.md` describes only those two uses, and a test fails if it names a module that does not exist.
- **WS12-6**: `FINE_TUNED_API_KEY`, `PRISM_TOOL_CALLING_ENABLED`, `SUPABASE_ANON_KEY` (the backend field; the frontend still reads the env var through docker-compose), `ACR_TELEMETRY_DB` and `ACR_PROFILES_PATH` deleted. `cors_origins_list` stays: `effective_allowed_origins` reads it now, so the audit row is stale. `WATERMARK_INGRESS_INSPECT` is wired, on the user's decision: `sanitize_for_prompt` skips the ingress scrub when it is false, `.env.example` says that this also weakens the hidden-character injection defence, and a test covers both settings. `tests/architecture/test_settings_fields_are_read.py` fails on any Settings field nothing reads; a planted dead flag fails it.
- **WS10-11 (D11)**: `stocks.py` uses yahooquery only. A failed lookup is logged with its traceback instead of `except Exception: pass`, and an unknown symbol returns an error naming it. `yfinance` left `requirements.txt`; the lock, recompiled in `python:3.15-slim`, loses yfinance, peewee, platformdirs, protobuf and pytz with no other version change. `numpy` was already declared.
- **WS12-15**: `test_mixins_{cognitive,delphi,jury}.py` renamed to `test_{cognitive,delphi,jury}_phases.py`; `CLAUDE.md` no longer lists `application/mixins/`. The skill maps were brought back in line with the tree.
- Ratchets: ruff 2024 to 1945, silent-failure 89 to 87, vulture 288 to 269, bandit 88 to 84. Two `.importlinter` ignores for the deleted `search_phases` imports are gone, so contract 2 goes from 50 to 48. Each was measured on `main` first in a clean worktree and matched the CI value there. mypy is left at 423: it counts 11 fewer here, but this machine already counts 41 fewer than CI on `main`.

---

## Phase 11 — Docs truth and close

Runs last, because every earlier phase changes a count or a file list.

| ID | Files | Fix | Check |
|----|-------|-----|-------|
| WS11-2, WS11-3, WS1-12 | `CLAUDE.md` | Replace hand-written counts with `gen:` markers or delete them. Add the `self-refine` row. Remove the `mixins/` tree entry. State the live contract counts by pointing at `count_importlinter_exceptions.py`. | The generated-docs drift check covers the new markers. |
| WS11-5, WS11-8, WS9-12 | `CLAUDE.md` sections 10 and studio, `map-ui-next` | Describe the hooks as they are. Remove the `graphify-out` claims or say how to create it. Correct the fonts to the `fonts.ts` values. Say which `spec/` files are unwritten. | Read against the tree. |
| WS11-4 | `AGENTS.md`, `tests/conftest.py` | The licence is BUSL-1.1. Remove `--run-slow` or register it. Remove the `-n auto` claim. Point at `requirements.txt` instead of copying versions. | Every command in the file runs. |
| WS11-6 | `ARCHITECTURE_MINDMAP.md`, `docs/CODEMAPS/*`, ADR-004 | Cut the bodies down to what the generator keeps true; delete the rest. Remove SearXNG. Mark the ADR figures with their date. | A doc test that every file path the docs name exists. |
| WS11-7 | `docs/ENVIRONMENT.md`, `.env.example` | Generate the table from `Settings` fields plus a registry of direct `getenv` calls. | A test that every variable read under `src/` is documented, and the reverse. |
| WS11-11 | `docs/plans/audit-remediation-*.md`, `map-docs` | A `Status:` line on every audit plan. One line per `tests/test_audit8/9/10` file pointing at its plan, or a note that it has none. The number 8 collides with those test files; note it here and keep this file name, because the audit report already cites it. | Read. |
| WS11-13, K13 | The five stale skill maps, `reasoner-pipeline` skill | Run `/update-maps`, then `python scripts/check_skill_maps.py --update`. Fix the 19-method list. | `check_skill_maps.py` exits 0. |
| WS11-14 | `README.md`, `PRODUCT.md`, `CONTRIBUTING.md`, `SAAS.md`, `CHANGELOG.md`, `docs/METHODS.md` | Replace the counts with a pointer to the capabilities page or with markers. Add self-refine. State the tested Python version. | The path doc test above. |

Then close the audit:

1. Re-score T1 to T10 in `docs/audits/audit-8-2026-11-23.md`. Each target is a pass, or a
   fail with a named, dated reason you accepted.
2. Write the new contract-1 and contract-2 counts, the ruff `--max`, the coverage floors and
   the vulture maximum into `CLAUDE.md`.
3. Run a short second audit over the files this plan changed. It must find no new "Must fix".
4. Set this file's `Status:` line to Closed, with the PR list and the date.

**Phase 11 outcome (2026-12-02, branch `audit8-phase11-docs`).**

- **WS11-2, WS11-3, WS1-12**: `CLAUDE.md` counts are `gen:` markers or are gone; the Self-Refine
  row is added; the HyperGate section names six parallel sub-agents, StakesDetector included. A
  Ratchets table states every live limit (contract 1 35, contract 2 48, ruff 1945, mypy 423,
  silent failures 87, vulture 269, bandit 84, coverage 60/80 and the package floors), each
  checked against the workflow and re-run on this branch.
- **WS11-5, WS11-8, WS9-12**: section 10 says the post-commit hook runs only after
  `git config core.hooksPath .githooks` and that CI's `generated-docs-drift` enforces it anyway;
  `graphify-out/` is created by `/graphify`, not by a hook; the studio section names the real
  fonts, which `spec/` files are written and which are stubs, and says the three studio hooks
  are not wired.
- **WS11-4**: `AGENTS.md` states BUSL-1.1, points at `requirements.txt` and `ui-next/package.json`
  for versions, and its test commands match `pytest.ini` (no `-n auto`, no `--run-slow`, which
  was never registered, so `tests/conftest.py` needed no change).
- **WS11-6**: `ARCHITECTURE_MINDMAP.md`, `docs/CODEBASE_MINDMAP.md` and `docs/CODEMAPS/*` are cut
  from about 4,100 lines to about 220: what the generator keeps true plus pointers to the map
  skills. SearXNG is gone. ADR-004's model figures are dated 2026-07-08.
  `tests/unit/test_doc_paths.py` fails on any repo path those docs, the README and the ADRs name
  that does not exist.
- **WS11-7**: `scripts/gen_environment_doc.py` writes the `docs/ENVIRONMENT.md` table from an AST
  scan of every environment read under `src/` (188 variables; `--check` for CI).
  `tests/unit/test_environment_doc.py` checks both directions and that `.env.example` names
  only documented variables. Fourteen documented variables nothing reads were removed, and
  `SERVER_PORT`'s default is corrected to 8003. The `.env.example` comment on `TRUSTED_PROXIES`
  said "leave empty to disable"; production refuses to boot that way, and it now says so.
- **WS11-11**: every earlier audit plan has a `Status:` line. `map-docs` explains that
  `test_audit8_auth_billing`, `test_audit8_data`, `test_audit8_run_path` and `test_audit9_*`
  come from an earlier numbering with no plan file, and `test_audit10_hardening` from plan 6.
- **WS11-13, K13**: `map-ui-next`, `map-ops`, `map-tests` and `map-docs` updated;
  `check_skill_maps.py --update` written and exits 0. The `reasoner-pipeline` skill lists the 25
  methods and how to print them.
- **WS11-14**: README, PRODUCT, CONTRIBUTING and SAAS point at the capabilities page instead of
  typing counts, add Self-Refine and state the tested Python versions (3.15 main suite, 3.12
  coverage gate). `docs/METHODS.md` gains a Self-Refine section. `CHANGELOG.md` states no current
  counts and is unchanged.
- **Close**: T1-T10 re-scored (audit section 1a). A second, independent read of this branch's
  diff found no Must fix; its two Should fix items were the `.env.example` comment above and a
  question whether the mindmap cut is wanted (it is: WS11-6 asks for it; no inbound anchor
  links to the removed sections exist).
- **Still open at close**: WS3-8 (MCP outside `admit_run`, so T4 stays PARTIAL), WS1-8 and
  WS1-10 (next architecture plan), D1 values, the package coverage targets (not re-measured),
  and the live-only checks (slot Lua on a real Valkey, drain under a live run, a live Caddy
  certificate).

## Deferred (Nice to have, file not open in any phase)

| IDs | Reason |
|-----|--------|
| WS1-8, WS1-10 | Port moves and one composition root: wide, and no behaviour changes. Done 2026-12-03 (Follow-up outcome). |
| WS2-12 | Done 2026-12-03: the dead handler went in Phase 6, and the stale "default off" comment in `application/pipeline.py` now states that `WORKFLOW_RUNNER_ENABLED` defaults on. |
| WS3-9, WS3-10, WS3-14 | Done 2026-12-03. WS3-9: the spend tracker's fallback to the in-process counter goes through `degraded("spend.shared_counter")`, so it logs and counts `reasoner_degradation_total`. WS3-10: a `past_due` subscription keeps its tier for 7 days from `past_due_since` (`domain/saas.entitled_tier`, migration `20261203_000100`). WS3-14: a reservation and its release no longer move `lifetime_granted`/`lifetime_spent` (`domain/credits.lifetime_deltas`), and an admin grant to an unknown user returns 404, not 500. |
| WS5-13 | Done 2026-12-03: `_bridge_loop` builds one client and closes each pubsub before reconnecting. |
| WS6-15 | Done 2026-12-03 (deferred-backlog PR B): `alembic-schema-contract` in `test.yml` runs `upgrade head`, `downgrade -1`, `upgrade head`. Rollback past one step stays by restore (DEPLOY.md). |
| WS7-13, 7-14, 7-15 | Done 2026-12-03 (PR B): `tests/utils/subprocess_env.py` gives every `sys.executable` child `PYTHONPATH=src`; the Stripe fixture uses `monkeypatch.setenv`; `order-dependence.yml` runs the fast suite nightly under pytest-randomly with seeds 1-3; the tests that could not fail now assert an observable result, each checked by breaking the code once. |
| WS8-14, WS8-15 | Done 2026-12-03 (PR B) in-repo: every action is SHA-pinned with a `# vX.Y.Z` comment, every workflow has top-level `permissions: contents: read`, `tests/unit/test_workflow_pins.py` enforces both; compose images were already digest-pinned; `sandbox-worker` has a `/health` healthcheck and DEPLOY.md states the socket-proxy trust boundary. Open: rootless Docker or gVisor on the sandbox host (infrastructure). |
| WS9-7, 9-10, 9-13 (rest), 9-14, 9-15, WS10-12 | UI weight and leftover raw values. Done 2026-12-03 (backlog PR C): history list holds summaries and opens the full record on click; layout lengths moved to `tokens.css` with a guard test (`src/styles/no-raw-lengths.test.ts`); `usePrefersReducedMotion` is a `useSyncExternalStore` hook and framer-motion and rehype-highlight are gone; the root `package.json`/`package-lock.json` are deleted; `globals.css` durations use the `--dur-*` tokens. |
| WS10-14, WS10-15 | Done 2026-12-03 (PR B): aiocircuitbreaker is MIT upstream (wheel LICENSE and GitHub; PyPI metadata is empty); `THIRD_PARTY_NOTICES.md` is generated by `scripts/gen_third_party_notices.py`. gunicorn now runs `-k uvicorn_worker.UvicornWorker` from the declared `uvicorn-worker` package, `cryptography<51`, requirements header fixed, lock regenerated. |
| WS11-10, WS11-12 | Done 2026-12-03 (PR B): CLAUDE.md and `integration-live.yml` say how to count the lane instead of a number, and date the 482.94s timing; 81 broken relative links fixed and `tests/unit/test_doc_links.py` checks every tracked doc. |
| WS12-4 | Not deleted: wired in, off by default (2026-12-03). The owner chose to keep ACR Phase 6. `bootstrap.init_online_learning()` builds the learner only when `ACR_ENABLED` and `ACR_LEARNING_ENABLED` are both true; it learns from finished API runs and, in `adaptive` mode only, may re-assign a preset's own generator models within `core/learning_guard.check_learned_assignment`. Design: `docs/plans/acr-implementation-plan.md` §6.6. Not exercised on a billed run. |
| WS12-9 | Dead scaffolding. A separate lean pass after this plan. |
| WS12-10 to 12-14 | Done 2026-12-03 (lean pass, branch `audit8-lean-pass`): dead Valkey duplicates and the run_state shim, zero-reference symbols, `AuthService`/`refresh_session`/duplicate limiters, one vendor-to-bloc table in `core/model_policy.py`, and pure-move splits of `api/__init__.py`, `image_generation.py`, `serializers.py` and `api/dependencies.py` (provisioning cache, service providers, then `credit_deps`, `quota_deps` and `rate_limit_deps`, with every importer and test patch repointed). |

## Not covered by this plan

- Load testing on a real deployment, a third-party penetration test, legal review of the
  privacy and retention rules, and model output quality. The audit excluded them too.
- Deploy topology: whether the backend or Next is reachable directly. It sets the severity
  of WS4-2 and WS4-5. Tell me the topology and I will re-rank them.
- Live Stripe and PayPal behaviour, and real Stripe event ordering. Phase 1 uses mocked runs.

## Done means

- Every "Must fix" and every accepted "Should fix" is merged, each with its test.
- T1 to T10 are re-scored. Each is a pass, or a fail with a reason you accepted.
- The contract-2 count, the ruff `--max` and the coverage floors are no worse than at the
  baseline (50 declared, 2050, gate 60%), and the new numbers are in `CLAUDE.md`.
- `CLAUDE.md`, `AGENTS.md` and the skill maps match the tree.
- The second, short audit pass finds no new "Must fix".

---

## Follow-up outcome (2026-12-03, branch `audit8-close-gaps`)

- **WS3-8**: `api/run_admission.py` splits `admit_run` into its request checks and `_hold_run`,
  which holds the id claim, the pipeline owner, the in-flight slot, the quota slot and the
  reservation, and releases them newest first, shielded. `admit_mcp_run` is that holding half for
  MCP. Both paid MCP tools use it, so MCP now counts against the in-flight cap and a cancel or
  refusal releases everything. `docs/MCP.md` states the 409/429/402/503 refusals. T4: PASS.
- **WS1-8**: six ports moved to `core/ports` with no shims; 11 contract-1 lines retired
  (`--max 35` -> `--max 24`).
- **WS1-10**: `inject_core_ports()` now also wires the decision and memory ports, so the stdio
  MCP server gets memory and jev too. `reasoner/bootstrap.py` (outside the layers, like `main`)
  registers the event-bus subscribers; `persist_all_events` moved to
  `infrastructure/persistence/event_store.py`. Contract 2 `--max 48` -> `--max 45`. The unread
  `core.search.set_build_provider` hook is deleted.
- **Coverage**: measured from CI, not locally (figures in the audit's section 1b). Every package
  target is met. The coverage job now installs the `mcp` extra; domain and core floors rose to
  92 and 85.
- Ruff 1945 -> 1939 (import sorting in the files touched). Silent failures 87, bandit 84 and
  vulture 269 are unchanged.
- **Still open**: D1 (the owner's placeholder values) and the live-only checks.
