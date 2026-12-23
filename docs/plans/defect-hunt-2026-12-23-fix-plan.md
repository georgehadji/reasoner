# Defect hunt 2026-12-23: fix plan

Status: A, B and C merged (PRs 387, 388 and 390). D7 is decided
(2026-12-23): a search failure raises.

Hunt of `main` at 31c74f1a (after PR 380) over the infrastructure code that the
2026-12-18 audit did not read. 17 verified defects: 2 HIGH, 7 MEDIUM, 8 LOW, plus one
suspected. Cite them in code as "hunt 2026-12-23 D7": plain `D7` already means other
findings in this repo.

16 fixes were tested on a scratch copy: 39 of 50 proof tests fail on `main`, and all 50
pass with the fixes. D7 has no code yet; its section is a design. Additions that are not
in the tested patch are marked **(untested)**.

## Architecture rules every fix follows

From CLAUDE.md section 1 (Phase D) and `.importlinter`:

1. **Fix at the owner.** The change goes in the layer that owns the broken property, not
   where the symptom shows.
2. **`application/` reaches infrastructure only through `core/ports`.** No fix adds an
   `application -> infrastructure` import. Contracts 1 and 2 stay at 24 and 45.
3. **Adapters translate errors into `core/exceptions`.** `infrastructure/` defines no
   exception class; `tests/architecture/test_layer_boundaries.py` enforces it.
4. **A swallowed failure uses `core/degrade.degraded()`**, so the run reports it.
5. **Reuse before adding.** No new class, port, setting or dependency. The only new
   constant is a timeout in `core/constants_limits.py`.

| Layer | Fixes |
|---|---|
| `core/` | D7 (port contract), D8 (constant) |
| `application/` | D1, D7 (service and flows) |
| `infrastructure/` | D2, D4, D5, D6, D7 (adapters, widgets), D8, D9, D10, D11, D12, D14, D15, D17 |
| `api/` | D3, D13, D16 |

## Delivery

Three PRs. A and B touch disjoint files and can be built in parallel. C edits files that
both change, so it starts after they merge.

| PR | Findings | Files |
|---|---|---|
| A `fix/widget-execution` | D1, D2, D3, D9, D10, D11, D12, D13, D14, D17 | `application/handlers/handlers.py`, `api/routes/widgets.py`, `infrastructure/widgets/{calculator,stocks,weather,discover}.py` |
| B `fix/llm-and-startup-hardening` | D4, D5, D6, D8, D15, D16 | `infrastructure/watermark/rewriter.py`, `infrastructure/search/discovery.py`, `infrastructure/llm/image_generation.py`, `core/constants_limits.py`, `infrastructure/persistence/feedback_store.py`, `api/error_handler.py` |
| C `fix/search-failure-contract` | D7, suspected S1 | search port, three adapters, `SearchService`, flows, three widgets |

**Do not split D1, D3, D9 and D13.** Today D1 makes every matched
`/api/widget/execute` call fail, which hides the other three. Fixing D1 alone would start
returning wrong percentages (D9) and charging for error payloads (D13).

## PR A: widget execution

### D1. Every `/api/widget/execute` call that reaches a widget fails (HIGH)

- **Broken property:** a widget that ran returns its result.
- **Cause:** `handlers.py:474,483` use `EventType.WIDGET_EXECUTED` and `WIDGET_FAILED`.
  `EventType` aliases `PipelineEventType`, which has neither. The widget runs, then
  `AttributeError`; for a paid widget the provider has already been paid.
- **Change:** import `WidgetEventType` from `core/events/domain_events.py` and use it in
  both places. Its members are already in `EVENT_CLASSES`.
- **Tests** (`tests/test_api_widget_execute.py`): a matched query returns the widget's
  data; a failing widget reports the failure. The existing tests only assert that the
  reply is a dict, which is why this was missed. Make them assert `widgets`.

### D3. Naming a widget without a query is refused as prompt injection (MEDIUM)

- **Cause:** `routes/widgets.py:129` sanitizes `req.query`, which defaults to `""`.
  `sanitize_for_prompt` blocks empty text by contract (`tests/test_sanitization.py`).
- **Owner:** the route. The sanitizer keeps its contract.
- **Change:** `sanitize_for_prompt(req.query)[0] if req.query.strip() else ""`. When
  `auto_detect` is false and `widget_type` is missing, return
  `{"error": "widget_type is required", "detected": False}`.
- **Tests:** a named widget works without a query; injection text is still refused; a
  missing `widget_type` returns the error. The existing
  `test_explicit_execution_missing_widget_type_returns_error` covers the last one, and it
  caught a regression in the first version of this fix.

### D13. A paid widget's error payload is charged (LOW)

- **Cause:** `BaseWidget.execute` reports `success=True` for any returned dict, including
  `{'error': ...}`, and `routes/widgets.py:154` trusts it.
- **Change:** use the rule `legacy_widgets.py:123` already has: `served` needs `success`
  and no `error` in `data`. `BaseWidget` stays as it is, because the legacy routes pass
  the error payload through.
- **Tests:** a paid widget returning an error is refunded; a real result is charged.

### D2, D11. Stock quotes never work; the symbol can be read as `PRICE` (HIGH, LOW)

- **Cause D2:** `stocks.py:92` calls `Ticker(symbol).price(symbol)`. In yahooquery 2.4.1
  `price` is a property that returns a dict, so every lookup raises `TypeError`.
- **Cause D11:** in `(?:stock|stock price|share price)\s+...` the first alternative wins,
  so "AAPL stock price" captures `price`.
- **Change:** `price = Ticker(symbol).price`. The first pattern becomes
  `(?:(?:stock|share) price|stock(?!\s+price))\s+(?:(?:for|of)\s+)?([a-z]+)`.
  `_execute_impl` uppercases the symbol once and uses that value for the lookup too;
  today only `/api/stocks` uppercases it **(untested)**.
- **Tests** (`tests/test_widget_guards.py`): the fake `Ticker` must expose `price` as a
  property, or the test repeats the defect. Cover a known symbol, an unknown symbol, a
  lowercase symbol and the phrasings above.

### D9, D10, D14. Calculator (MEDIUM, LOW, LOW)

- **D9 cause:** the percentage pattern captures only the first number, so "15% of 200"
  answers 15. "What is 2 + 2?" and `2^10` match and then fail.
- **D9 change** (`calculator.py`, the widget's patterns and `_extract_from_match`):
  - "what is" pattern: `^what(?:'?s|\s+is)?\s+(.+?)\??$`;
  - percentage pattern: `(\d+(?:\.\d+)?\s*%\s*of\s*[\d\s+\-*/.()]+)`, which keeps a
    trailing `+ 5`;
  - rewrite `N% of M` to `(N*M/100)` and `^` to `**`, in the widget only.
    `/api/calculate` keeps its documented syntax.
- **D10:** `1e308*10` gives `inf`, which JSON cannot carry, so `/api/calculate` answers
  500. Refuse a non-finite float next to the existing complex-number check.
- **D14:** `sum(1,2,3)` is documented and always fails, because Python's `sum` takes an
  iterable. Register `lambda *args: sum(args)`.
- **Behaviour change:** "15% 200", without "of", no longer triggers the widget.
- **Tests** (`tests/test_widgets_calculator.py`): each case above, plus `10%3` as modulo.

### D12. Weather truncates place names (LOW)

- **Cause:** `[a-z\s]+` cuts "Zürich" to `Z` and "St. Louis" to `St`, and "weather
  forecast for Paris" captures `forecast for Paris`.
- **Change:** one shared `_PLACE = r"([^\W\d_](?:[^\W\d_]|[\s.'-])*)"` in the four
  patterns, with optional `forecast` and `in|for`.
- **Tests** (`tests/test_widget_guards.py`): Zürich, Malmö, St. Louis, Αθήνα, Paris.

### D17. Discover drops every date (LOW)

- **Change:** `discover.py:107` reads `published_date`, the key the Tavily and Brave
  adapters emit, in place of `publishedDate`.
- **Tests** (`tests/test_widget_guards.py`): a result's date reaches the payload.

## PR B: LLM and startup hardening

### D4. Western-only runs skip the watermark rewrite (MEDIUM)

- **Cause:** `rewriter.py:88` takes the first cross-bloc candidate. For a US answer that
  is DeepSeek, which `registry.build_provider` refuses in a western-only run, so the
  rewrite is skipped although Mistral is allowed.
- **Change:** `select_rewrite_model` also skips a candidate when
  `not model_policy.is_allowed(bloc_of(alias))`. The refusal in `build_provider` stays
  the enforcement point; this only stops picking a model it will refuse.
- **Tests** (`tests/unit/test_egress_rewrite_phase.py`): US origin under a western
  restriction picks Mistral; unrestricted choice is unchanged; no allowed candidate
  returns None.

### D5, D6. One bad reply turns smart search off for 5 minutes (MEDIUM)

- **Cause D5:** `_decompose_query` caches `[]` under the query alone, so fallback models
  2 and 3 read the cached failure and are never called.
- **Cause D6:** a reply inside a `json` code fence is always dropped, because
  the split on the fence marker keeps the text after the closing fence. It also breaks
  the CLAUDE.md rule that LLM JSON goes through `core/parsing`.
- **Change:** parse with `extract_json_any`, imported inside the function to avoid a new
  E402. It returns None on failure. Cache only a non-empty result.
- **Tests** (`tests/test_decompose_json_guard.py`): garbage then valid tries model 2;
  fenced JSON is used; an object reply raises; a good result is still cached.

### D8. A stalled prompt enhancement uses the whole image budget (MEDIUM)

- **Cause:** `enhance_image_prompt` has only the 120 s HTTP timeout, against a 105 s
  budget for the whole request.
- **Change:** `IMAGE_GEN_ENHANCEMENT_TIMEOUT_SECONDS: float = 20.0` in
  `constants_limits.py`, and `async with asyncio.timeout(...)` around the call. The
  existing handler falls back to the raw prompt. Apply the same bound to
  `_rewrite_prompt_for_policy_safety`, which has no limit either **(untested)**.
- **Tests** (`tests/test_image_generation_routes.py`): a stalled enhancement still
  reaches the image model with the raw prompt.

### D15. A repeated entry in legacy feedback stops startup (LOW)

- **Cause:** the one-time JSONL import (`feedback_store.py:187`) raises `IntegrityError`
  in the constructor, which `routes/feedback.py` runs at import.
- **Change:** `INSERT OR IGNORE`: the first rating wins.
- **Tests** (`tests/test_feedback.py`): a file with a duplicate imports once.

### D16. A cancelled error insert raises in its callback (LOW)

- **Change:** `error_handler.py:63` checks `not t.cancelled()` before `t.exception()`.
- **Tests** (`tests/unit/test_http_error_detail.py`): cancelling the tracked task raises
  nothing.

## PR C: search failure contract

### D7. A dead search backend charges the caller (MEDIUM)

- **Broken property:** a caller pays only for a search that was performed, and an outage
  does not look like "no results".
- **Cause:** all three adapters turn every error into `[]`, and `SearchService.search`
  does it again and caches an adapter's `[]` for 60 s. So `/api/search` answers 200 and
  charges; its 503 and refund code does not run for a backend failure. `/api/discover`
  charges for a "Demo Mode" placeholder and caches it for 5 minutes. The image and video
  widgets are paid and their adapter calls swallow errors the same way.
- **Owner:** the port. `SearchServicePort` never says what `[]` means.

**Decision** (owner, 2026-12-23): **make failure raise** (the steps below). The callers are
already written for it: `/api/search` has the 503 and refund path, `direct.py:180` says
"if the search fails too, it raises and the driver sends the error frame", and all 13
flow call sites catch exceptions. The rejected alternative was `served = bool(results)` in the
route: one line, but an outage would still read as "no results", and a genuine empty
search would become free although the provider was paid.

Steps, inner ring first **(all untested)**:

1. **`core/ports/search_port.py`:** state the contract in the docstring. `[]` means the
   backend answered and found nothing. Any other outcome raises
   `ProviderUnavailableError`.
2. **Adapters** (`PerplexitySearchClient`, `TavilyAdapter`, `BraveSearchAdapter`,
   including `search_images` and `search_videos`): keep the log line, then
   `raise ProviderUnavailableError("Search backend unavailable") from exc`. The message
   stays generic because it can reach the user in an error frame. A missing key raises
   the same error. Do not use `AuthenticationError` for it: the runner treats that as
   fatal for the whole run.
3. **`application/services/search_service.py`:** remove the `try/except`. A failure
   propagates and is not cached. A genuine `[]` is still cached.
4. **Flows:** 11 of the 13 `_search` helpers use a silent
   `except Exception: return []`. Once the adapters raise, change them to
   `return degraded("<method>.search", [], exc=exc, state=state)`, as
   `dialectical_phases.py:270` does. `state` is in scope at all of them. A run then
   continues as today, and its output says that evidence search failed. Sites:
   `article_phases.py:136`, `brainstorming.py:38`, `coding_phases.py:43,84`,
   `debate.py:42`, `dialectical_phases.py:63,360,624`, `jury.py:39`,
   `perspective_phases.py:72`, `writing_phases.py:103`.
5. **Widgets:** `DiscoverWidget._search_web` returns `degraded(..., None, exc=exc)`. If
   nothing was found and at least one query failed, the widget returns
   `{'error': 'Trending content is unavailable'}`. Delete the demo placeholder; a genuine
   empty result is `results: []`. The image and video widgets return an `error` payload
   when no key is set, and let an adapter failure raise. `legacy_widgets.py:123` and the
   D13 rule then refund and skip the cache with no route change.
6. **No change needed:** `smart_search` tolerates failed sub-queries and raises only when
   its last direct search fails. `main.py`, `headless.py` and `prism_research.py` already
   catch and log.

- **User-visible changes:** `/api/search` answers 503 during an outage; a web-search run
  ends as failed instead of "No relevant web search results were found"; Discover returns
  an error instead of a placeholder. No UI caller of `/api/discover` was found.
- **Tests that assert the old behaviour, to change on purpose:**
  `test_api_error_returns_empty` (`tests/test_perplexity_search_client.py`),
  `test_search_service_fallback_on_failure` (`tests/test_search_client_factory.py`),
  `test_a_dead_search_backend_is_not_an_empty_topic`
  (`tests/unit/test_widget_and_image_signals.py`), and the no-key and failure cases in
  `tests/test_brave_media_search.py`.
- **New tests:** plain and smart `/api/search` with a dead backend give 503 and a refund;
  a genuine `[]` gives 200 and a charge; a failure is not cached; Discover during an
  outage is refunded and not cached; one failed sub-query still serves the others; a
  dead backend in the debate flow completes and records a degradation; the web-search
  stream ends with an error frame and outcome `failed`.

### S1. Brave `freshness` value (suspected)

- **Evidence:** `brave_adapter.py:68` sends `p3m`. Brave documents `pd`, `pw`, `pm`, `py`
  and `YYYY-MM-DDtoYYYY-MM-DD`. If Brave rejects it, every general, academic and code
  search through Brave fails. Its real reply was not observed, because that needs a live
  call.
- **Change:** send no `freshness` for general, academic and code searches. A 90-day range
  was built first and dropped in review: if Brave ignores `p3m`, the range would newly hide
  every older source.
- **Tests** (`tests/test_brave_media_search.py`): only news (`py`) and social
  (`pw`) send the parameter.

## Not in this plan

- HTTP clients from `get_search_client*` may never be closed. Not verified: measure open
  sockets over repeated searches first.
- Tavily `full_content` can be None, and `_download_image_url` accepts a reply with no
  content type. No wrong behaviour was shown.
- `SQLiteCallTelemetryStore` has no writer, so the admin leaderboard is always empty. That
  is a missing feature, not a defect.
- The 20 LOW items (I12 to I31) of the 2026-12-18 audit. Fixed separately afterwards; tests
  `test_i12` to `test_i30` in `tests/test_defect_hunt_fixes.py`.
- Two CA tests in `tests/test_deploy_review_followups.py` fail on the development machine
  without these changes. The cause was not investigated.

## Gates for every PR

- Each new test fails on `main` and passes with the fix.
- Add tests to the existing files named above, so the test-file count stays at 525.
- `scripts/ruff_ratchet.py --max 1829`, `bandit_ratchet.py --max 81`,
  `vulture_ratchet.py --max 250`, `mypy_ratchet.py --max 423`, and
  `count_importlinter_exceptions.py` at 24 and 45.
- `scripts/silent_failure_ratchet.py`: 82 for A and B. PR C removes 11 counted sites, so
  71 is expected. Lower the limit in the same PR in `.github/workflows/test.yml`,
  `scripts/ci-local.sh` and the CLAUDE.md table, using the measured number.
- Fast lane: `pytest tests/ -m "not slow and not integration" -n auto --dist loadscope`,
  with vendor keys unset. The billed lane is not run.
- `scripts/check_skill_maps.py`; refresh `map-docs` for this file if it reports staleness.

## Rollback

There is no migration. Revert C before A or B. After C ships, watch
`reasoner_degradation_total` for the new search sites and the 503 rate of `/api/search`:
a rise means a search outage that used to be invisible.
