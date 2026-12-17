# Defect audit 2026-12-16: fix plan

Audit of `main` at c0115891 (after PR 352). Thirteen findings in three areas. This
plan places each fix in the layer that owns the broken property, per the Phase D
dependency rule (CLAUDE.md section 1): `domain/` and `core/` stay dependency-free,
`application/` reaches infrastructure only through ports or the duck-typed repos it
already uses, `api/` and `infrastructure/` are adapters.

Evidence: **confirmed** = read in source by the reviewer, not only by an audit
agent; **reported** = agent analysis, re-check before editing.

## Delivery

Three PRs. They touch disjoint files, so they can be built in parallel; ship A first.

| PR | Findings | Files | Order |
|----|----------|-------|-------|
| A `fix/billing-refund-ownership` | 1, 6, 4 | billing_service, subscription_repo, one Alembic revision, api/dependencies | first: 1 is a live regression from PR 352 |
| B `fix/run-stream-lifecycle` | 3, 5, 7, 12, 13 | websocket/manager, api/execution/pipeline, api/__init__ lifespan | any order |
| C `fix/llm-retry-and-accounting` | 2, 8, 9, 10, 11 | flows/runner, flows/services, llm/executor, llm/router, application/pipeline | any order |

**Deploy note.** Until PR A ships, every automatic duplicate refund from PR 352 can
debit the user's real credits. Do not deploy PR 352 without A.

## PR A: billing and auth

### 1. Duplicate PayPal refund claws back real credits (Medium, confirmed, regression)

- **Broken property:** a refund debits credits only when the refunded payment bought
  them. A subscription row that never became live never set the user's tier, so it
  bought nothing (credits are the tier's monthly allowance, `credit_service.py:97`).
- **Path:** `_is_duplicate_live` cancels and refunds the duplicate. PayPal sends
  `BILLING.SUBSCRIPTION.CANCELLED`; `_paypal_cancel` finds no row and
  `record_paypal_cancel_tombstone` inserts a cancelled row under the real user. Then
  `PAYMENT.SALE.REFUNDED` resolves that row's user in `_paypal_refund` and calls
  `claw_back_credits`. If REFUNDED arrives first it is dead-lettered, and the replay
  debits later.
- **Owner:** the subscription repository knows whether a row was ever live; the
  billing service decides whether to claw back. Nothing changes in `domain/`.
- **Change:**
  1. Alembic revision: `ALTER TABLE subscriptions ADD COLUMN IF NOT EXISTS
     activated_at TIMESTAMPTZ`. Backfill `activated_at = COALESCE(created_at, now())`
     for every existing row, which keeps today's behaviour for history. Downgrade
     drops the column.
  2. `subscription_repo._upsert_once` and the status-update writes set
     `activated_at = COALESCE(activated_at, now())` whenever they write a status in
     `LIVE_STATUSES`. `record_paypal_cancel_tombstone` and any cancelled-only insert
     leave it NULL. Cancelled is terminal, so a NULL row stays NULL.
  3. New repo method `subscription_was_live(*, stripe_sub_id=None, paypal_sub_id=None)
     -> bool | None` (None = no row). Webhooks get the raw Postgres repo, not the
     cached wrapper, so the wrapper is untouched. There is no port for this repo
     today; `BillingService` uses it duck-typed, like `get_user_by_paypal_sub_id`.
  4. `_paypal_refund`: after resolving the owner, if `subscription_was_live(...)` is
     False, log and return without clawing back. An unknown owner still raises
     `UnresolvedBillingOwnerError` (dead-lettered, replayable).
- **Tests** (`tests/test_billing_refunds_duplicates.py`): CANCELLED then REFUNDED for
  a duplicate debits nothing; REFUNDED first, dead-lettered, replayed after the
  tombstone, debits nothing; a refund on a once-live PayPal subscription still
  debits. Migration: upgrade and downgrade on the live-PG test container (port
  55499, never 55432).

### 6. Stripe refund on an older, cancelled subscription is ignored (Low-medium, reported)

- **Broken property:** the duplicate guard in `_claw_back` (`billing_service.py:315`)
  skips any charge whose subscription differs from the latest row, not only
  duplicates. After cancel and re-subscribe, a refund or dispute on the old, paid
  subscription claws nothing back.
- **Change:** replace the `other` comparison with the rule from finding 1:
  - row exists and was live: claw back;
  - row exists, never live (a stored duplicate): skip;
  - no row: keep today's rule (skip when the user holds a different subscription,
    else claw back), which covers the never-stored duplicate.

  Mark `past_due` only when the refunded subscription is the user's current one; a
  refund on the old subscription must not downgrade the new one.
- **Tests:** cancel A, subscribe B, refund A: credits debited, B untouched; refund of
  a duplicate checkout: still skipped.

### 4. API keys skip the deleted-account check (Low, security, confirmed)

- **Broken property:** a logged deletion refuses the account everywhere. JWTs are
  refused from the first `account_deletion_log` row; `_resolve_api_key`
  (`dependencies.py:215`) checks only the `users` row. During erasure, and
  permanently after a PARTIAL erase, the key can start billed runs and re-create
  erased data.
- **Owner:** the API auth adapter. Reuse `account_is_deleted` (`dependencies.py:65`),
  which exists for credentials that outlive a request and raises on lookup failure.
- **Change:** in `_resolve_api_key`, after loading the owner, call
  `account_is_deleted(owner.id)`. Deleted: 401 "Invalid or revoked API key", the same
  as a missing owner. Lookup error: 503, fail closed, as `_ensure_user_in_db` does.
  Cost: one indexed lookup per key-authenticated request.
- **Tests** (nearest key-auth suite, e.g. `tests/test_audit9_api_auth.py`): a key
  whose user has a deletion row gets 401; a failing lookup gets 503.

## PR B: run stream lifecycle

### 3. WS buffer stays COMPLETE, so a re-run on the same id loses every event (Medium-low, confirmed)

- **Broken property:** a finished run's buffer must not block the next run on that id,
  and an empty subscription set must not linger.
- **Owner:** `infrastructure/websocket/manager.py`.
- **Change:**
  1. `unsubscribe`: delete `self.subscriptions[pipeline_id]` when the set becomes
     empty, so idle eviction can drop the buffer.
  2. `broadcast_to_pipeline`: when the state is COMPLETE and the incoming event is a
     `start` frame (`sse_observer.py:138`), call `_drop_replay_locked` and continue as
     a new OPEN buffer. The `WS_REPLAY` state machine needs no new edge.
- **Tests:** subscribe, run to `done`, then `start` plus events on the same id: the
  subscriber receives them; unsubscribe leaves no key.

### 5. Stop racing a finished run; the driver swallows its own cancellation (Low, confirmed)

- **Location:** `api/execution/pipeline.py:402-407`.
- **Change:**
  1. Check `run_task in done` before `cancel_watch in done`; a run that finished wins.
  2. Replace `contextlib.suppress(asyncio.CancelledError, Exception)` with
     `await asyncio.gather(run_task, return_exceptions=True)`, and re-raise when the
     driver itself is being cancelled (`asyncio.current_task().cancelling()`), so
     `wait_for` and disconnect still see the cancel.
- **Tests:** both futures done in one tick: the completed path runs; an outer
  `wait_for` timeout during the cancel still yields the timeout frame.

### 7. Cancelled frame not broadcast over WS (Low, reported)

- **Change:** `stream.emit` to `stream.both` for the cancelled frames at
  `pipeline.py:406`, `:486`, `:668`. Confirm `cancelled` is in the manager's
  `_TERMINAL_EVENT_TYPES`.
- **Hypothesis, test first:** `_teardown` may cancel a pending broadcast of the last
  `error`/`done` frame. If the test fails, wait for tracked broadcast tasks with a
  short bounded `asyncio.wait` before `conn_context.cleanup()`.
- **Tests:** a WS subscriber sees `cancelled` after Stop.

### 12. Shutdown can abort and skip later closes (Low, reported)

- **Location:** `api/__init__.py:228-239` (lifespan).
- **Change:** await both background tasks with
  `asyncio.gather(task, return_exceptions=True)` and log a non-cancel exception, so
  the bus drain and the event store, Valkey and pool closes always run. Add
  `ConnectionManager.stop_bridge()` (cancel and await `_bridge_task`, close the
  pubsub) and call it from the lifespan.
- **Tests:** a maintenance task that died with an exception: the lifespan still
  closes the pool (spy).

### 13. WS replay can arrive after newer live events (Low, reported)

- **Location:** `manager.py:253-266`.
- **Change:** hold the per-connection lock across the replay loop so a live send
  cannot interleave. First check whether `send_to_connection` takes that lock itself
  (re-entry would deadlock); if so, split out a lock-free inner send used by both.
- **Tests:** a live broadcast issued mid-replay arrives after the replayed frames.

## PR C: LLM retry and accounting

### 2. Error retry replays the cached bad reply (Medium, confirmed)

- **Broken property:** a retry of a phase that failed on a semantically empty reply
  (`EmptyReplyError`, `retryable = True`) must be able to get a different answer.
  The executor caches any non-empty, untruncated raw reply (`executor.py:549`); the
  runner's error retry (`runner.py:354-358`) sends the identical prompt and hits the
  cache. The bad entry also serves every run of that problem for the 1-hour TTL.
- **Owner:** the application layer already owns this decision: `services.call_llm`
  sets `bypass_cache_read` for a quality-hint retry (`services.py:143-158`). Extend
  that mechanism; do not move cache policy into infrastructure.
- **Change:** in the runner's error-retry branch, mark the phase as retrying (a
  transient attribute, like `_run_fatal` and `_current_phase_key`, cleared where the
  quality hint is popped). In `call_llm`, set `bypass_cache_read=True` while the
  current phase is marked. The retry's good reply overwrites the bad entry, since
  the key is the same.
  - shortcut: a retry that also fails leaves the bad entry for later runs, whose own
    retry then bypasses it. Evict on `_require_output` failure if telemetry shows it.
- **Tests:** a phase gets `{"thesis": ""}` then a real thesis; with caching on, the
  retry calls the model again and the phase succeeds.

### 8. Cancelled cascading call leaves its cost unbooked (Low, reported)

- **Location:** `executor.py:306-401`; the cascading loop has only `except Exception`.
- **Change:** extract the existing cancelled-call accounting (`:468-479`) into a
  helper `_book_cancelled_call(...)` and call it from both the standard and the
  cascading paths before re-raising.
- **Tests:** cancel during a cascading `router.call`: input-token cost recorded,
  `CancelledError` propagates.

### 9. Degraded enhanced-problem translation goes undetected (Low, reported)

- **Location:** `application/pipeline.py:659-665`.
- **Change:** treat `enh_result.degraded` like the main text's degradation a few lines
  above: restore the original texts, leave the pivot off, and append a
  `phase_warnings` entry. Reachable only from a seeded or resumed state.
- **Tests:** a seeded state with a distinct `enhanced_problem` and a degrading
  translator: the pivot stays off and a warning is recorded.

### 10. Direct-provider fallback skipped when a role has no router fallback (Low, reported, needs a decision)

- **Location:** `router.py:763-775` and `:800-812`, the branches where `fallback` is
  None.
- **Decision:** `MULTI_PROVIDER_FALLBACK_ENABLED` defaults to true and the direct lane
  exists for OpenRouter outages, but it fires only after a second failure.
  Recommended: also call `_try_direct_fallback` in the `fallback is None` branches.
  Check `docs/MULTI_PROVIDER_FALLBACK_PLAN.md` for a stated reason first. The
  western-only gate in `build_fallback_provider` still applies.
- **Tests:** primary fails, no fallback configured, flag on: the direct provider is
  called.

### 11. Truncation retry drops the first call's discarded spend (Low, reported)

- **Location:** `executor.py:650-656`.
- **Change:** carry `discarded_cost_usd`, `discarded_input_tokens` and
  `discarded_output_tokens` from the original metadata into `retried_metadata`,
  summed with the retry's own.
- **Tests:** first call has discarded spend and comes back truncated; the billed cost
  includes it.

## Gates for every PR

- Each new test fails on `main` and passes with the fix (stash check).
- `ruff`; `scripts/ruff_ratchet.py --max 1832`; `scripts/silent_failure_ratchet.py
  --max 86`; mypy ratchet 423. No rise; lower the limit in the same PR if a count
  falls.
- `lint-imports`: contracts 1 and 2 stay at 24 and 45 exceptions. No new
  `application -> infrastructure` import.
- Fast lane only: `pytest -m "not slow and not integration" -n auto --dist loadscope`.
  The billed lane is not run.
- PR A: Alembic upgrade and downgrade on the live-PG test container before merge.
- `scripts/check_skill_maps.py` after adding the migration; refresh `map-ops` if it
  reports staleness.
