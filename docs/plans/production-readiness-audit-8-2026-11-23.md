# Production-readiness audit 8 and remediation plan — 2026-11-23

Baseline: main at `7b2cf8c2`. Audits 1-7 are closed (`docs/plans/audit-remediation-*.md`).
This plan has two parts. Part A says how to check the whole project. Part B says how every
finding gets fixed. Part B cannot list the fixes yet, because the audit has not run. It
fixes the process, the rules and the items already known to be open.

Labels: VERIFIED (read or executed), INFERENCE (follows from code, not executed), UNKNOWN
(not checked).

## What "production-grade" means here

"Almost perfect architecture" is not measurable, so the audit checks these targets instead.
Each one is pass/fail with a named piece of evidence.

| # | Target | Evidence |
|---|--------|----------|
| T1 | The dependency rule holds with no undeclared exception | `PYTHONPATH=src lint-imports --no-cache` passes in CI; `tests/architecture/` passes |
| T2 | `.importlinter` contract 2 exceptions only fall, and each remaining one has a retirement note | count in `.importlinter` vs 52 at opening (2026-09-17) |
| T3 | No known bug that gives a wrong result, loses data or loses money | audit report has zero open "Must fix" |
| T4 | Every billed path goes through one admission sequence and is idempotent | trace of each billed endpoint to `api/run_admission.py` |
| T5 | No remotely reachable security hole (auth bypass, SSRF, injection, traversal, IDOR) | security workstream report, each finding with a request that proves it |
| T6 | Correct at the expected load: several uvicorn workers, many concurrent users | no per-process state that must be shared; no check-then-write race on money or quota |
| T7 | Risky logic has a test that fails when it breaks | coverage gate 60% today (69% measured 2026-09-29); target 80% on `application/`, `api/`, `domain/` |
| T8 | A deploy can be done, observed and rolled back from the docs alone | runbook walk-through on a clean machine or container |
| T9 | UI meets the quality floor: 320px, keyboard focus, reduced motion, WCAG 2.2 AA, LCP <= 2.0s lab | `spec/qa-report.md`, Lighthouse run on the dev server |
| T10 | Docs state only what a test or a command proves | every "verified" in `CLAUDE.md` and `AGENTS.md` names a test |

Assumed load: a multi-tenant SaaS with paid runs, several workers behind a proxy, Postgres
and Valkey shared between workers. If that is wrong, T6 changes.

---

## Part A — Audit plan

### A0. Rules for the audit

- Read-only. No code changes, no commits.
- Every finding needs a concrete case: this input or situation gives this wrong result. No
  case, no finding.
- Before reporting, check the finding against audits 1-7 so nothing closed is re-reported.
- Before calling code unused, grep the whole tree, including tests, fixtures, config and
  string references.
- No live billed calls. The `slow`/`integration` lane runs only if the user approves the
  cost (see A4).
- Each workstream says what it did not read.

### A1. Workstreams

Each workstream is one read-only subagent (Sonnet 5.5; Haiku 5.5 for pure inventory). They
run in parallel because none writes. Load the `map-*` skill for the folder first.

| WS | Scope | Method | Targets |
|----|-------|--------|---------|
| 1. Architecture | `src/reasoner/**` layering, ports, CQRS, event sourcing | Run import-linter and `tests/architecture/`. List every `ignore_imports` line and whether it is still needed. Find function-level imports that dodge the module-level AST test. Find `application/` code that names an `infrastructure/` concrete. Check shims (`models.py`, `pipeline.py`) still only re-export. | T1, T2 |
| 2. Pipeline correctness | `application/flows`, `application/handlers`, `phases/`, `subagents/`, `hypergate/` | `defect-hunt` protocol: boundary cases, error paths, partial state on failure, `--resume` with old state, JSON parsing through `extract_json` only. Snapshot and replay paths. | T3 |
| 3. Money | `run_admission`, `run_metering`, credits, spend limits, Stripe/PayPal webhooks, `pricing_resolver`, `ProviderRouter.call_cost_usd` | Trace each billed endpoint from request to ledger write. Check reserve/settle/refund on every exit path, including cancel and exception. Check idempotency keys and webhook replay. | T3, T4, T6 |
| 4. Security | `api/**`, auth, CSRF, rate limiter, sanitization, sandbox worker, uploads, MCP tools, `ui-next/src/app/api/**` proxy routes | `security-review` plus the reachable-path filter from `security-bounty-hunter`. Per endpoint: auth dependency, owner check, input validation. SSRF on any user-supplied URL. Prompt-injection invariants from `CLAUDE.md` §5 (memory never in a system prompt, blind phase-2 generators, hardened prompts, Western-only choke point). | T5 |
| 5. Concurrency and scale | per-process caches, locks, the maintenance loop, rate limiter, circuit breaker, SSE and WebSocket managers | List every module-level mutable. For each: is it correct with N workers? Look for check-then-write, unbounded growth, a query per item, blocking calls in async code. | T6 |
| 6. Persistence | SQLite event store, Postgres stores, `migrations/`, Valkey use, user-data erasure registry, retention | Migrations apply cleanly from empty and from the previous version. Every table has an owner, a retention rule and an erase path. Transactions around multi-write operations. Run against the local `reasoner-pg-test` container on port 55499. | T3, T6 |
| 7. Tests | `tests/**`, `pytest.ini`, CI lanes | Coverage per package. Find risky modules with no test (money, auth, parsers, writes). Find tests that cannot fail (mock the thing under test, assert nothing). Order-dependence sweep. Report whether the billed integration lane has run since 2026-09-06. | T7 |
| 8. Ops and deploy | `Dockerfile`s, `docker-compose.yml`, `.github/workflows/**`, `.githooks/`, env docs, health and metrics endpoints, Sentry, logging | Build all three images from the repo root. Check health/readiness, graceful shutdown, secrets handling, required env vars fail fast at boot. List every advisory CI gate and every hook that no longer runs. Check rollback and backup steps exist. Review open PR #200 (Oracle Cloud runbook) as part of this. | T8 |
| 9. Frontend | `ui-next/**` | `tsc --noEmit`, vitest, Playwright. `frontend-reviewer` and `qa-auditor` agents. Token discipline (no raw values outside `tokens.css`), a11y on forms and dialogs, SSE hook error and reconnect paths, IndexedDB migration, bundle size, Lighthouse on the dev server at 320px and desktop. | T9 |
| 10. Dependencies | `requirements*.txt`, lockfile, `ui-next/package.json`, `sdk/typescript` | `pip-audit`, `npm audit`, licence check, unused and duplicate dependencies, pins that block upgrades (for example `tenacity<9.2.0` for `google-genai`). | T5, T8 |
| 11. Docs truth | `CLAUDE.md`, `AGENTS.md`, `README`, `docs/**`, skill maps | Every count and every "verified" claim against the code. `scripts/update_mindmap_meta.py` and `scripts/check_skill_maps.py` report no drift. List stale plans in `docs/` that can be archived. | T10 |
| 12. Lean | whole repo | `ponytail-audit` and `chisle-audit`: dead code, duplicate helpers, one-implementation abstractions, mixins left after the move to WorkflowStrategy, unused config flags. | supports T1, T7 |

### A2. Finding format

Every workstream returns findings in this shape, so they merge without rewriting:

```
ID:        WS<n>-<k>
Title:     one line
Where:     path:line
Label:     VERIFIED | INFERENCE | UNKNOWN
Case:      the input or situation, and the wrong result
Severity:  Must fix | Should fix | Nice to have
Fix:       the smallest change that works, and where it belongs (layer, port, adapter)
Test:      the test that would fail today
```

### A3. Verify and merge

1. Pool all findings. Drop duplicates and anything closed by audits 1-7.
2. Verify every "Must fix" by a second, independent read or by running a failing test.
   INFERENCE findings that cannot be verified stay labelled INFERENCE.
3. Write one report: `docs/audits/audit-8-2026-11-23.md`. It holds the T1-T10 scorecard,
   numbered findings in three groups, and the "not checked" list.
4. Stop. The user reads the report before Part B starts.

### A4. Cost and time

Twelve subagents, then a verify pass. No billed API calls unless the integration lane is
approved; that lane took 482.94s for its 98-test real-call subset on 2026-09-06 and costs
real OpenRouter spend.

---

## Part B — Remediation plan

### B0. Known open items (seed backlog, all VERIFIED from `CLAUDE.md` or this session)

These go into the report whether or not a workstream rediscovers them.

| # | Item | Target |
|---|------|--------|
| K1 | `.importlinter` contract 2 still carries declared `application -> infrastructure` exceptions | T2 |
| K2 | `domain/preset_core.py` imports `core/ports/model_registry_port.py`; retire by making `PRESETS` lazy, then injecting | T1 |
| K3 | `lint-imports` exits 1 on a clean checkout on Windows (unmatched-ignore warnings) | T1 |
| K4 | Ruff ratchet is at 2050 violations | T7 |
| K5 | Coverage is 69% against an 80% warn line | T7 |
| K6 | `quality.yml` budgets are advisory, not enforced | T9 |
| K7 | `post-commit`/`post-checkout` hooks are unreachable since `core.hooksPath` moved to `.githooks/`; mindmap and graph go stale | T10 |
| K8 | Studio hook wiring lives in a gitignored `.claude/settings.json`; absent on a fresh clone | T9 |
| K9 | The billed integration lane is deselected everywhere and rots unless run by hand | T7 |
| K10 | 2 MCP tests fail with `mcp` 2.x; `test_jev_router` slow-JEV test is flaky under `-n 4` | T7 |
| K11 | The app image cannot start without Postgres on 5432 and a writable DB path; no smoke test covers image start | T8 |
| K12 | PR #200 (Oracle Cloud deploy) is open and unreviewed | T8 |
| K13 | Five skill maps are stale (`map-api`, `map-docs`, `map-reasoner-root`, `map-tests`, `map-ui-next`); `scripts/check_skill_maps.py` exits 1 on main | T10 |

### B1. Triage

- **Must fix**: wrong result, security hole, data or money loss, breaks at the assumed load.
  All of these are fixed.
- **Should fix**: risky code with no test, real slowness, duplication, layering exceptions.
  All of these are fixed unless the user rejects one by number.
- **Nice to have**: fixed when the file is already open for another finding. Otherwise
  listed as deferred in the plan, with the reason.
- Any finding whose fix needs a product or policy choice becomes a decision row (D1, D2, ...)
  with a recommendation. No phase that depends on a decision starts before the user answers.

### B2. From findings to phases

1. Group findings by the files they touch, not by workstream. One phase owns a set of files;
   no two phases edit the same file unless one is ordered after the other.
2. Order: money and security first, then data, then correctness, then architecture ratchets,
   then tests and ops, then UI, then lean. Dead-code removal goes last so it does not
   conflict with fixes.
3. Write `docs/plans/audit-remediation-8-2026-11-23.md` in the audit 7 format: ground rules,
   decisions, phase table with dependencies, then one section per phase naming files, the
   fix, its placement and its test.
4. Phases with disjoint files run as parallel sessions in separate worktrees. One PR per
   phase, merge commits only, no force-push.

### B3. Ground rules for every fix (carried over from audit 7)

- **Placement.** The fix goes in the layer that owns the broken rule. No guard in a lower
  layer to hide an upper-layer failure. New behaviour reaches adapters through an existing
  port; add a port only where none exists.
- **Layering only improves.** No phase adds an `.importlinter` exception. Contract 2's count
  falls or stays.
- **No new exception classes under `infrastructure/`.** Use `core.exceptions`.
- **No new pattern for one case.** Reuse the idiom the module already has.
- **One test per fix** that fails before and passes after, named in the PR body.
- **Ratchets move in the same PR**: ruff `--max` in `test.yml` and `scripts/ci-local.sh`;
  coverage floor when a phase raises coverage.
- **Billed paths** keep one admission sequence and their idempotency keys.
- **Propagation-resistance invariants** (`CLAUDE.md` §5) are never weakened.
- **`ui-next/`**: LF line endings, no raw design values, no `tailwind.config.ts`.
- **Living docs**: run `CSRF_ENFORCE_BACKEND=false python scripts/update_mindmap_meta.py`
  and `python scripts/check_skill_maps.py` after adding or removing a file.
- **Lockfile**: edit `requirements.lock.txt` by hand or compile under Python 3.14 on Linux;
  a Windows compile produces a diff CI rejects.

### B4. Gates before each PR

```
python -m pytest tests/ -m "not slow and not integration" -n 4 --dist loadscope
PYTHONPATH=src lint-imports --no-cache
python scripts/ruff_ratchet.py --max <N>
cd ui-next && npx tsc --noEmit && npx vitest run      # UI phases only
```

After each PR opens: bind it, read CI, fix failures on that branch. Run `/code-review` on
the phase diff before merge.

### B5. Done means

- Every "Must fix" and every accepted "Should fix" is merged, each with its test.
- T1-T10 are re-scored in the audit report. Each target is pass, or fail with a named,
  dated reason the user accepted.
- Contract 2 count, ruff `--max` and the coverage floor are each no worse than at the
  baseline, and the new numbers are written into `CLAUDE.md`.
- `CLAUDE.md`, `AGENTS.md` and the skill maps match the tree.
- A second, short audit pass over the changed files finds no new "Must fix".

## Not covered by this plan

- Load testing against a real deployment (needs a staging environment).
- A third-party penetration test.
- Legal review of the privacy and retention rules.
- Model output quality (benchmarks); this plan checks the software, not the reasoning.
