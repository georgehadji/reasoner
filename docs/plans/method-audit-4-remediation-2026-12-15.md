# Reasoner method audit 4: fix plan

Date: 2026-12-15. Audited commit: `main` at `7d5ea101`. Executor: Claude Sonnet 5.5.
Repository: `C:\Users\tesse\Documents\Vibe Coding\Reasoner` (GitHub `georgehadji/reasoner`).

This plan fixes the 20 numbered findings of the fourth method audit and the 14
smaller ones that the report left out (S1 to S14 here). Nothing in it has been
implemented. Line numbers are from `7d5ea101`; re-read each site before you
change it, because another branch (`fix/fast-local-tests`) is in flight.

Paths are relative to `src/reasoner/` unless they start with `tests/` or `docs/`.

---

## 0. Rules for the executor

### 0.1 Workspace

1. Do not work in the main checkout. Another session has it on another branch.
   Create a worktree per work package:
   `git worktree add .worktrees/audit4-a -b fix/method-audit-4-a origin/main`
2. First commit of package A: copy this file to
   `docs/plans/method-audit-4-remediation-2026-12-15.md`. Later code comments
   cite it by that path and the finding id, as the code already does for
   earlier audits (`audit 8, WS2-1`, `FLOW-10`).
3. Keep LF line endings. Check with `git ls-files --eol` on changed files
   before each commit.
4. Never read or print `.env`. Never run tests that call live providers.
   Run offline tests with `python -m pytest tests/ -m "not slow and not integration"`.
5. Before each commit, scan the staged diff for secrets
   (`sk-[A-Za-z0-9_-]{20,}`, `AKIA[0-9A-Z]{16}`, `-----BEGIN [A-Z ]*PRIVATE KEY`,
   `ghp_[A-Za-z0-9]{30,}`).
6. Commit, push and open a PR only when the user asks. Merge with a merge
   commit (`gh pr merge --merge`), and only when asked.

### 0.2 Gates that must stay green

Run all of these before you call a package done. The limits are exact: a
ratchet fails when the count rises, and also when it falls and the limit is
not lowered with it.

| Gate | Command | Limit |
|---|---|---|
| Tests | `python -m pytest tests/ -m "not slow and not integration"` | all pass |
| Ruff | `python scripts/ruff_ratchet.py --max 1841` | 1841 |
| mypy | `python scripts/mypy_ratchet.py --max 423` | 423 |
| Vulture | `python scripts/vulture_ratchet.py --max 250` | 250 |
| Silent failures | `python scripts/silent_failure_ratchet.py` | 87 |
| Layers | `PYTHONPATH=src lint-imports` | 0 broken contracts |
| Layer AST test | `python -m pytest tests/architecture/test_layer_boundaries.py` | pass |

A new `try/except` that swallows an error raises the silent-failure count.
Every `except` you add must re-raise, or append to `state.errors` and log.

### 0.3 Method for every finding

1. Reproduce: write the test named in the finding. It must fail on `main`.
2. Fix at the place that owns the broken rule (see section 1), with the
   smallest change. Reuse the helper named in the finding.
3. The test passes. The gates pass.
4. If the cited code does not match what this plan says, stop on that finding,
   write down what you found, and go on with the next one. Do not force a fix.

Put new tests in `tests/test_method_audit4_<package>.py` (the repo already has
`tests/test_method_audit3_shared.py` and `tests/test_method_audit3_generative.py`).
Use the stub-services pattern those files use; no network.

---

## 1. Architecture and the pattern for each module

Reasoner is layered (import-linter contract 1, top to bottom):
`healing > api > application > documents > infrastructure > neuro > subagents >
phases > hypergate > presets > ... > core > domain > utils`.
A module may import only from layers below it. Contract 2 additionally forbids
new `application -> infrastructure` concrete imports.

The rule for this plan: **reuse the idiom the module already has. Add no new
class, layer, wrapper or config flag.** No finding here needs a new design
pattern; each one is a place where an existing pattern was not applied.

| Module | What it is | Paradigm to keep | Idiom to reuse for the fixes |
|---|---|---|---|
| `core/parsing.py` | Parsing of model replies | Pure functions, no state, no I/O | "Parse, don't validate": turn a loose value into a typed one at the boundary with `coerce_list`, `safe_float`, `str(x or "")`. Callers below never see `None` where a list or string is expected. |
| `core/constants_limits.py` | Limits and tables | Plain data | Add table entries; guard them with a parametrised ratchet test so a new phase name cannot be forgotten. |
| `phases/*.py` | Prompt builders | Pure functions `state -> str` | No I/O, no mutation. Fence every non-literal text with `_wrap_user_input` (user text) or `_wrap_external_content` (model or web text). Language line from `get_language_instruction`. |
| `phases/_context.py` | Builds the synthesis context | Pure projection of state | Allowlist what leaves the process. Coerce at the projection. |
| `application/flows/<method>.py` | Phase table per method | Declarative: a list of `PhaseStep` | Express a rule as data (`critical=True`), not as code in the runner. |
| `application/flows/<method>_phases.py` | Phase bodies | Async functions `(state, services) -> None`; fan-out with `asyncio.gather(return_exceptions=True)` | Guard clauses and fail fast: `require_survivors(...)` for fan-out, `raise PhaseError(...)` for a single call with empty output, early `return` with a recorded error when the input of a non-critical phase is blank. One `try/except` per independent call. |
| `application/flows/runner.py` | Runs the table | Template method (fixed loop, steps vary) | Do not change the loop. Fix behaviour by changing the step table or the phase body. |
| `application/flows/services.py` | `PipelineWorkflowServices` | Port (interface) the phases call | A run option a phase needs is exposed here as a read-only attribute, as `perspectives` already is. |
| `application/pipeline.py`, `api/execution/pipeline.py` | The two drivers | Imperative orchestration | Both drivers must perform the same steps in the same order. When they differ, move the web driver to the CLI order; do not add a third path. |
| `api/execution/sse_observer.py` | Web event stream | Observer | Emits what the run did. It must not decide outcomes; the driver maps the outcome. |
| `infrastructure/translation/*` | DeepL and LLM translators | Adapters behind a port | The adapter owns the provider's wire format (language codes, token limits). Callers pass domain values. |
| `application/services/serializers*.py` | State to frames | Pure functions | Derive from state; no hidden dependence on a field only one driver sets. |

Where a rule is owned (use this to decide where a fix goes):

- "A reply field has the right type" is owned by the code that parses the reply
  (the phase body, right after `extract_json`), not by each later reader.
- "A critical phase produced something" is owned by that phase body.
- "A run without an answer is not a success" is owned by the flow's step table.
- "Provider X wants code Y" is owned by the adapter for X.
- "What is sent to a model" is owned by the prompt builder or `_context.py`.

---

## 2. Work packages

Five packages, one branch and one PR each, in this order. A and B touch
different lines of the same phase files, so do B after A is merged or rebase.
C, D and E are independent of each other.

| Pkg | Theme | Findings |
|---|---|---|
| A | Reply parsing and empty output | 5, 7, 17, 19, S9, S10, S11 |
| B | Flow rules: criticality, convergence, partial failure | 6, 8, 9, 10, 20, S6, S7, S8 |
| C | Prompts, limits, language | 1, 2, 4, 11, S1, S2, S3 |
| D | Drivers, translation, privacy, options | 3, 12, 13, 14, 15, 16, 18, S4, S5, S12 |
| E | Flag-gated paths | S13, S14 |

Severity order if time is short: 1, 2, 3, 5, 6, 4, then the rest of "must fix"
(7 to 12), then 13 to 20, then S-items.

---

## 3. Package A: reply parsing and empty output

Pattern: parse at the boundary; fail fast on empty output of a critical phase.

### A1 (finding 5). A numeric answer crashes Synthesis
- Where: `phases/_context.py:154`; sources at
  `application/flows/cognitive_phases.py:142-151, 226-234, 598-605, 709-717`.
- Cause: `SolutionCandidate.content` holds the model's raw `answer` (`42`,
  `None`); the context slices it as a string.
- Fix: coerce where the reply is parsed, in each of the four phase bodies:
  `content=str(data.get("answer") or "")` (same for the other three keys).
  Also make `_context.py:154` total: `str(_get_attr(c, "content", "") or "")[:content_limit]`.
  The first is the owner fix; the second is defence in depth in the same PR.
- Check for PoT: an answer of `0` must stay `"0"`, so use
  `"" if v is None else str(v)` there, not `or ""`.
- Test: PoT reply `{"answer": 42}` then build the synthesis context; expect no
  exception and `"42"` in the context. Second case `{"answer": 0}`.

### A2 (finding 7). Empty replies pass critical first phases
- Where: `application/flows/debate_phases.py:29-47`;
  `jury_phases.py:76-90`; `delphi_phases.py:74-82, 166-174`;
  `dialectical_phases.py:79-80, 133-134, 281-282, 367-368, 520-523, 612-624`.
- Cause: `extract_json("")` returns `{}`; `{}` is appended as a result;
  `require_survivors` counts it.
- Fix, fan-out phases (debate, jury, delphi): inside the per-call coroutine,
  raise `PhaseError` when the main field is blank, so the item goes to
  `failures` through the existing `isinstance(r, Exception)` branch.
  - Debate opening: main field `content`.
  - Jury generator: main field `solution`. Also wrap the first `extract_json`
    in `try/except ParseError` that sets `data = {}`, so the existing rescue
    call at `:79` runs for a prose reply (same fix as
    `cognitive_phases.py:687-692`).
  - Delphi round 1: at least one of `estimate_*` value or label. Revision
    rounds: `revised_*`.
- Fix, single-call critical phases (the six in `dialectical_phases.py`): after
  parsing, `if not <primary>: raise PhaseError(...)`, as
  `cognitive_phases.py:54-55` does. Primary fields: `hypotheses`, `questions`,
  `failure_narrative`, priors list, `thesis`, abstraction.
- Fix, debate judging (`debate_phases.py:150-162`): skip with a recorded error
  unless both sides have a non-blank opening.
- Do not change `extract_json`; many callers rely on `{}` for empty input.
- Test: one parametrised test over the nine phases: stub reply `""` and reply
  `{}`; expect `PhaseError` (or, for one failed side of a fan-out, the item in
  `state.errors` and the other kept). Add a jury case: prose reply, then valid
  JSON on the rescue call; expect one candidate.

### A3 (finding 17). `null` where a list is expected
- Where: `phases/coding.py:122-123, 173, 240-241, 299-302`;
  `application/flows/writing_phases.py:300`;
  `application/flows/article_phases.py:290-291`; `quality/criteria.py:294`.
- Fix: normalise the spec once where it is stored
  (`application/flows/coding_phases.py:146`): for each file entry set
  `dependencies`, `public_interface`, `key_decisions` through `coerce_list`.
  At the remaining read sites use `coerce_list(d.get(k))` in place of
  `d.get(k, [])`. In `criteria.py:294` use `safe_float`.
- Review issues that arrive as strings (`coding.py:240-241, 299-302`): map a
  `str` item to `{"issue": s}` when the review reply is parsed, not at each
  reader.
- Test: spec with `"dependencies": null` and `"public_interface": null`;
  expect a prompt string, no exception. `probability: "0.08"` and `null` in
  the criteria rule.

### A4 (finding 19). Qualitative Delphi shows "Median: None"
- Where: `phases/delphi.py:84-87`; same pattern at
  `application/services/renderers/_render_delphi.py:40`.
- Fix: a small local pure helper in `phases/delphi.py`:
  first value that `is not None` among the candidate keys, else `"unknown"`.
  Use it for median and spread. Check the layer order before you share the
  helper with the renderer. If sharing breaks a contract, repeat the three
  lines in the renderer.
- Test: stats `{"median": None, "central_theme": "X", "iqr": None, "spread": "Y"}`;
  expect "X" and "Y" in the prompt and no "None".

### A5 (S9). A string `queries` reply becomes single-letter searches
- Where: `application/flows/dialectical_phases.py:45, 241, 337, 582`; same line
  in `debate.py:38`, `jury.py:36`, `brainstorming.py:35`,
  `coding_phases.py:37`, `perspective_phases.py:68`.
- Fix: `coerce_list(plan.get("queries"))[:3]`. Confirm first that
  `coerce_list("a b")` returns `["a b"]`, not a list of characters.
- Test: `{"queries": "tidal energy cost"}`; expect one search with that text.

### A6 (S10). Self-Refine drops flaws given as strings
- Where: `application/flows/self_refine.py:197-198`.
- Fix: map `str` items to `{"flaw": s, "severity": "MED"}`, as
  `iterative_critique_phases.py:130-135` does. Reuse that code if it can be
  imported without a cycle; otherwise the same three lines.
- Test: evaluator returns `"flaws": ["Missing the cost comparison"]`; expect it
  in the revision prompt.

### A7 (S11). Debate cross-examination: null or missing `rebuttal_content`
- Where: `application/flows/debate_phases.py:76-78, 111, 113, 124`.
- Fix: `text = str(entry.get("rebuttal_content") or "").strip()`; append only
  when non-empty, so the existing "no claims" guard at `:124` works.
- Test: `null` gives no exception; a missing key gives zero paid calls.

---

## 4. Package B: flow rules

Pattern: rules as data in the step table; guard clauses in phase bodies; each
independent call has its own failure handling.

### B1 (finding 6). Seven flows finish "completed" with no answer
- Where: `application/flows/research.py:25`, `debate.py:84`, `jury.py:66`,
  `delphi.py:34`, `multi_perspective.py:44`, `writing.py:36`,
  `brainstorming.py:70`.
- Fix: add `critical=True` to each Synthesis `PhaseStep`. Do not add a check to
  the runner or the drivers.
- Ratchet test: build every flow the factory can build
  (`application/flows/factory.py`) and assert that the step named "Synthesis"
  is critical. Coding has no Synthesis step by design; assert instead that its
  final assemble step is critical. This stops the next new flow from repeating
  the gap.
- Check: existing tests that expect a run to continue after a failed synthesis
  in these flows. If one pins the old behaviour, read why before changing it.

### B2 (S6). SoT completes when every sub-problem failed
- Where: `application/flows/cognitive.py:49-52`.
- Fix: `critical=True` on the SoT "Assemble" step. The comment at
  `cognitive.py:30-32` already states the intent.
- Test: all Solve calls fail; the run stops and reports failure.

### B3 (finding 8). Delphi converges without a quorum
- Where: `application/flows/delphi_phases.py:161-163, 197-214, 221-234, 241-243`.
- Fix: at the top of the convergence phase, compare the number of estimates in
  the latest round with round 1. If it is 0, fewer than round 1, or fewer
  than 3 (2 when the panel itself has 2): set `converged=False`, record the
  reason in `delphi_state` and `state.errors`, and return without the LLM
  call. Mirror the guard round 3 already has at `:186-189`.
- Test: round 1 `[10, 10, 50, 90]`, round 2 `[10, 10]` gives `converged False`.
  All round-2 calls fail gives zero LLM calls in convergence.

### B4 (S7). Delphi dissent for an expert with no answer
- Where: `application/flows/delphi_phases.py:258-260`; `phases/delphi.py:145`.
- Fix: when the outlier id has no entry in the latest round, skip the dissent
  call and record a note.
- Test: qualitative run with `outlier_expert` absent from the latest round;
  expect no dissent stored and no LLM call.

### B5 (finding 9). Iterative Critique picks the wrong "best answer"
- Where: `phases/iterative_critique.py:230-238`;
  `application/flows/iterative_critique_phases.py:264-270`.
- Fix 1, selection: among reviewed rounds, if the last one has verdict ACCEPT,
  return its answer. Otherwise take the highest total, and on a tie the latest
  round (`max` over `(total, index)`), the rule `self_refine.best_round` uses.
- Fix 2, round 1 with unusable generator output: raise `PhaseError` instead of
  storing "Error: could not parse generator output". In later rounds the
  existing "keep previous answer and mark degraded" stays
  (`tests/test_ic_generator_output.py:99` pins it).
- Fix 3: when every round is degraded, `_get_best_answer` returns `""`, so the
  critical Synthesis fails instead of presenting a placeholder.
- Test: scores round 1 = 10,10,10,5 REVISE; round 2 = 8,8,8,8 ACCEPT; expect
  the round-2 answer. A critic reply with no `scores`; expect the latest round.

### B6 (finding 10). "# Generation failed for X" ships as a code file
- Where: `application/flows/coding_phases.py:177-183`.
- Fix in `_generate_one`: when `content` is missing, use `raw` if present;
  otherwise `raise PhaseError(f"no content for {path}")`. The existing
  `isinstance(res, Exception)` branch then records the failure and
  `require_survivors` handles the all-failed case. Remove the placeholder
  string.
- Truncated JSON that is repaired to `{"path": ...}` takes the same raise path.
- Test: reply is a fenced block containing `{}`; expect the path in
  `state.errors`, not in the generated files.

### B7 (finding 20). One failed call throws away finished work
Four sites, same pattern: split one `try` into one per independent call, and
fall back to the last good value.

- Jury (`jury_phases.py:219-238`): verifier and meta-evaluator each get their
  own `try/except` that appends to `state.errors`. When `meta_evaluation` is
  missing, the ranking log must say "unweighted mean", not
  "reliability-weighted". Model: `debate_phases.py:135-141`.
- Brainstorming (`brainstorming_phases.py:42-64`): wrap `call_llm` per round;
  re-raise only when `is_run_fatal(exc)`; after the loop raise only if
  `all_ideas` is empty. In `quality/criteria.py:420` the retry reset must pop
  `raw_ideas` and `raw_idea_count`, not `clear()` the whole state (the web
  driver stores `config` there at `api/execution/pipeline.py:169`).
- Writing (`writing_phases.py:280-303`):
  `final_article = data.get("final_article") or data.get("article") or ws.get("article", "")`.
  In the draft phase (`:156-163`) raise `PhaseError` when the article is empty.
- Dialectical (`dialectical_phases.py:538-564`): Contradictions and Aufhebung
  return early with a recorded error when `antithesis` is blank.
- Tests: one per site. Jury: verifier raises, meta-evaluator still called.
  Brainstorm: round 3 raises a non-fatal error, ideas of rounds 1 and 2 kept.
  Writing: assemble reply unparseable, final article equals the draft.
  Dialectical: antithesis blank, zero further LLM calls.

### B8 (S8). Multi-perspective: stale "not ranked" warning after a good retry
- Where: `application/flows/perspective_phases.py:332-333, 355-375`.
- Fix: on the success path remove the pending `mp.critique` degradation and
  its `phase_warning`, where `ranking_degraded` is already cleared.
- Test: first scoring reply garbled, retry good; expect no `mp.critique` in
  `degradations` and no warning queued.

---

## 5. Package C: prompts, limits, language

Pattern: prompt builders stay pure; limits are data with a ratchet test.

### C1 (finding 1). Coding request cut to 500 characters
- Where: `phases/coding.py:75-77, 112, 133`.
- Fix: use the whole `state.problem`, wrapped once with `_wrap_user_input`.
  Remove the second wrap at `:77` and at `:133`. If a cap is needed for cost,
  use `TRUNCATION.LARGE_CONTENT`, the limit synthesis uses.
  Fallback spec `state.problem[:300]` at `coding_phases.py:151`: same change.
- Test: a 2,000-character request whose last sentence is a unique marker;
  expect the marker in both prompts and exactly one pair of user-input fences.

### C2 (finding 2). Article brief cut to 300 characters
- Where: `phases/article.py:134, 266`.
- Fix: full `state.problem`, same cap rule as C1.
- Test: as C1, for the outline and draft prompts.

### C3 (finding 11). Phases on the 90 s default timeout
- Where: `core/constants_limits.py:515-580`. Phase names come from
  `phases/coding.py:37-43`, `phases/writing.py:31-34`, and the brainstorming flow.
- Fix: add entries. Starting values (tune from the 8192-token call time the
  table already assumes, about 45 s):

  | Phase | Seconds | Reason |
  |---|---|---|
  | Library Research | 120 | web search |
  | Spec Analysis | 120 | one large call |
  | Code Generation | 300 | up to 12 files, semaphore 4, three waves |
  | CVE Search | 120 | web search |
  | Security Review | 120 | one call over all files |
  | Test Generation | 180 | one large call |
  | Source Retrieval | 240 | web search plus the augmentation pre-pass |
  | Outline | 90 | structure only |
  | Draft | 120 | same role as "First Draft" |
  | Fact-Check | 240 | up to three full-article calls |
  | Prior Art Search | 120 | web search |

  Remove table keys that no flow uses any more ("Retrieve Sources",
  "Humanize", "Style + Copy Edit (retry)") only after a grep of `src` and
  `tests` shows no reader.
- Ratchet test: extend `tests/test_article_pipeline_regression.py:81-100` (or
  add a sibling) to every flow from the factory: each `PhaseStep.name` must be
  a key of `PHASE_TIMEOUTS`.

### C4 (finding 4). One accented letter picks the wrong language
- Where: `phases/_shared.py:55-90`; fusion override at
  `application/pipeline.py:514-518`.
- Design: the heuristic may name a Latin-script language only on evidence that
  is exclusive to it. Everything else returns "English" and leaves the
  decision to the model-based detection in fusion.
  - Turkish: any of `ı ğ ş İ Ğ Ş`.
  - German: `ß`, or one of `ä ö ü` together with at least two German function
    words (`der die das und ist nicht wie ein`).
  - Spanish: `ñ ¿ ¡`, or an accented vowel together with at least two Spanish
    function words (`el la los que de cómo qué es`).
  - Keep the non-Latin branches (`_written_in`) as they are.
- Fusion override: keep "heuristic wins when the model says English" only when
  the heuristic result is a non-Latin script (script detection is reliable).
  For Latin languages the model's answer wins.
- `get_language_instruction`: for a language that is not in the map and is not
  English, return `f"Respond in {language}."`.
- Native methods skip the pivot. Trace where `state.language` is set for
  them (`application/pipeline.py:587`) and confirm the model-detected language
  reaches their prompts on both drivers; if fusion does not run for a native
  method, say so in the PR and keep the stricter heuristic as the only source.
- Tests (table-driven, in `tests/test_phases_shared.py`): keep the existing
  positives ("¿Cuál…" is Spanish, "Fransa'nın başkenti" is Turkish). Add:
  "Is a résumé needed for a café job?" is English; "Implement a façade pattern
  in Java" is English; "Comment ça marche ?" is not Turkish; "Como funciona a
  inflação no Brasil?" is not Turkish; "Wie funktioniert künstliche
  Intelligenz?" is German; instruction for "French" is "Respond in French."

### C5 (S1). Coding never states the reply language
- Where: `phases/coding.py` (`coding_assemble_prompt`);
  fixed English strings at `application/flows/coding_phases.py:270, 290`.
- Fix: add `get_language_instruction(state)` to the assemble prompt, with the
  sentence that it applies to prose (README, limitations), not to code.
- Test: `state.language = "Greek"`; expect the Greek instruction in the prompt.

### C6 (S2). Text placed in prompts without the fences
- Where: `phases/coding.py:134-140, 170-178, 195-196`;
  `phases/brainstorming.py:81-87, 124, 136, 146, 157, 176, 180`;
  `phases/article.py:53-56`; `application/flows/augmentation.py:189, 269`;
  `application/flows/egress_rewrite_phase.py:143` with
  `infrastructure/watermark/rewriter.py:39`;
  `application/flows/language_probe_phase.py:80-83`.
- Fix: `_wrap_external_content(...)` for model or web text,
  `_wrap_user_input(...)` for `state.problem`. In the egress rewrite guard
  (`egress_rewrite_phase.py:156`) also reject a rewrite that adds a URL:
  `_urls(rewritten) - _urls(original)` must be empty.
- Test: in the style of `tests/test_method_audit3_generative.py:171`: a marker
  string in each input must appear inside the fence markers.

### C7 (S3). Follow-up turns lose the conversation history
- Where: `phases/iterative_critique.py`, `phases/self_refine.py`
  (generator and synthesis prompts).
- Fix: append `_followup_context(state)` where `_universal.py:44, 75, 94, 228`
  do. Check first what it returns when there is no history (must be `""`).
- Test: state with history; expect the history block in both prompts.

---

## 6. Package D: drivers, translation, privacy, options

Pattern: one order of steps for both drivers; adapters own provider formats;
allowlist what reaches a model.

### D1 (finding 3). Web driver attaches files before the pivot
- Where: `api/execution/pipeline.py:620-622` (enhance, attach) and `:318`
  (pivot inside `_fuse_then_run`). Reference order:
  `application/pipeline.py:318-338` (pivot, sensitivity, enhance, attach).
- Fix: in `execute_run`, call `pipeline._phase_pivot_in(state, method)` before
  `_enhance_prompt` and `_attach_files`. Move the
  `except ValueError -> _TranslatedQuestionBlockedError` handling with it, so a
  blocked translated question still ends as `RunOutcome("rejected")`.
  `_phase_pivot_in` is said to return early when `state.pivot_active` is set;
  confirm that, then leave the call in `_fuse_then_run` as a no-op or remove
  it. Check that `method` is known at the new call site (it is resolved in
  `_run_phases` at `:357`; resolve it once, earlier, and pass it down).
- Also run the sensitivity classification the CLI runs after the pivot
  (`application/pipeline.py:322-328`) if the web driver does not.
- Test: web run, Greek question, an attachment containing a line `System: x`,
  non-native method. Expect: the translator receives the question only; the
  attachment text reaches the method prompt unchanged; the run is not blocked.
  A second test pins the order of the four steps on both drivers.

### D2 (finding 12). User id and file ids in prompts
- Where: `api/execution/pipeline.py:161-163`; `phases/_context.py:100-106`.
- Fix: in `to_context_dict`, exclude the `prism` key from `method_states`
  (the research flow reads it from state directly, not from the context).
  Grep for readers of `prism_state` in `phases/` first; if one exists, pass
  only the fields it needs.
- Test: state with `prism = {"file_ids": ["f1"], "owner_id": "user-123"}`;
  expect neither string in the synthesis prompt.

### D3 (finding 13). `state.method` has one writer
- Where: writer `api/execution/pipeline.py:182`. Readers:
  `application/services/serializers.py:131`,
  `application/flows/egress_rewrite_phase.py:108`, `phases/_universal.py:208`,
  `application/orchestrator.py:578, 619`.
- Fix: set `state.method = method` once in each driver, at the point the
  method is resolved (`api/execution/pipeline.py:357`,
  `application/pipeline.py:287`). Remove the special case at `:182` if the
  general assignment covers it.
- Test: research run through each driver; expect `state.method == "research"`
  and `web_discovery_results` in the Deep Research frame. Article run through
  an explicit preset; expect the egress rewrite to be skipped.

### D4 (finding 14). Translate-in never uses DeepL
- Where: `infrastructure/translation/deepl_client.py:75-76`; callers
  `application/pipeline.py:611, 633`.
- Fix in the adapter, which owns DeepL's format:
  `code = LANG_NAME_TO_ISO.get(source_lang, source_lang)` before `.upper()`.
  `LANG_NAME_TO_ISO` is in `core`, below `infrastructure`, so the import is
  legal. Do the same for `target_lang` so both directions share one rule; the
  mapping at `application/pipeline.py:667` then becomes redundant, leave it.
- Test: stub the HTTP client; `source_lang="Greek"`; expect `"EL"` in the payload.

### D5 (finding 15). Translated answers cut at 4096 tokens
- Where: `infrastructure/translation/llm_translator.py:52`.
- Fix: `max_tokens` from the input length (about `len(text) // 3`, with a floor
  of 1024 and the synthesis budget from `core/constants_limits.py:224` as the
  ceiling). When the reply's finish reason is "length" (read it from `meta`;
  check what the router returns), return a degraded result so the caller keeps
  the untranslated answer and adds a `phase_warning`, as it does for other
  translation failures.
- Test: stub router returns a truncated reply with the length finish reason;
  expect `degraded` and the original text kept.

### D6 (finding 16). Direct answers ignore uploads and failures
- Where: `application/orchestrator.py:305-309`;
  `api/execution/direct.py:128-130, 162-176`;
  `api/execution/pipeline.py:103-125, 600-608`.
- Fix 1: in `preflight`, treat a request with attachments or file ids as
  `force_pipeline`.
- Fix 2: `_answer_without_a_pipeline` returns the type of the terminal frame
  it streamed; the driver maps `cancelled` to `RunOutcome("cancelled")`, a
  `done` frame with errors to a failed outcome, and only a clean `done` to
  `RunOutcome("answered")`. The observer keeps emitting; the driver decides.
- Test: all providers fail on the direct call; expect no `PIPELINE_COMPLETED`
  event. Request with an attachment; expect the pipeline path.

### D7 (S4). Web-search route falls back to a non-search model silently
- Where: `api/execution/direct.py:80-107, 148-150`.
- Fix: when `web_search=True` and the search model fails, fall back to
  `_stream_web_search_results`; if that also fails, emit an error. Never
  answer a real-time question from model memory under the web-search prompt.
- Test: search model raises; expect the fallback or an error frame, and no
  frame with `errors: []`.

### D8 (finding 18). `--sequential` and `--top-k` do nothing
- Where: `application/pipeline.py:105-106`;
  `application/flows/services.py` (`PipelineWorkflowServices`);
  `application/flows/perspective_phases.py:103, 247-266, 353, 360`.
- Decision for the user before coding: wire the options, or remove them.
  Recommended: wire them, because the API, CLI help and cache key already
  carry them.
- Fix (wire): expose `parallel` and `top_k` on `PipelineWorkflowServices` as
  `perspectives` is exposed; in the phase read
  `getattr(services, "top_k", None) or MP_TOP_K` and choose the existing
  sequential branch when `parallel` is false.
- Test: `top_k=3` keeps three candidates; `parallel=False` makes the calls one
  after another (assert on call order with a stub that records overlap).

### D9 (S5). Egress rewrite on web runs after the answer was sent
- Where: `application/flows/runner.py:51-61`;
  `api/execution/sse_observer.py:444-447`;
  `application/flows/egress_rewrite_phase.py:192`.
- Fix: run the rewrite inside the Synthesis step, before the
  `before_synthesis_frame` hook that translates and streams, so the streamed
  text, the stored text and the memory text are the same and the rewrite sees
  the English text (as on the CLI). Do not add a second frame type.
- Read the runner's append logic and the observer hook fully before changing
  the order; this is the riskiest item in the package. If the change is not
  small, stop and report instead.
- Test: web run with the flag on; the streamed answer equals
  `state.final_solution.core_solution` after the run.

### D10 (S12). Spend outside the executor escapes the caps
- Where: ledger write `infrastructure/llm/executor.py:735`; cost added
  directly at `application/pipeline.py:614, 634, 684`; direct answers before
  `check_run_allowed` (`api/execution/pipeline.py:475` vs `:485`); CLI steps
  after the cap trips (`application/pipeline.py:409, 420, 424`);
  `application/flows/language_probe_phase.py:60-67`.
- Fix: one function that adds a non-executor cost to state through the same
  cap check the executor uses (find `_enforce_spend_caps`; reuse it, do not
  copy it). Use it at the three translation sites. Add the probe's cost from
  the deep copy back to the real state. Skip the CLI post-loop steps when
  `_spend_cap_exceeded` is set. Move `check_run_allowed` before the direct
  answer.
- Test: a translation cost that crosses the cap sets the cap flag; the probe's
  cost appears in `state.total_cost_usd`.

---

## 7. Package E: flag-gated paths

Both flags are off by default. Fix them last.

### E1 (S13). `ARTICLE_USE_ADAPTERS=1`: results and costs land on a throwaway state
- Where: `application/flows/article_adapters.py:74-81, 298-307, 471-476, 529, 533`;
  write-back at `application/flows/article.py:73-98`.
- Fix: pass the real state into `_run_phase_adapter` instead of building a
  minimal one; run synthesis on the real state in `_get_phases_adapter`. Delete
  the unused `gap_queries` at `:529` after a grep.
- First decide with the user whether the adapter branch is still wanted. If it
  is not, deleting it (and its flag) is the smaller and safer change.
- Test: flag on; `state.final_solution` is set and `state.total_cost_usd`
  includes the adapter calls.

### E2 (S13 cont.). Final Audit retry does not fit its deadline
- Where: `application/flows/article_phases.py:461-464`.
- Fix: guard the retry with `next_round_fits(durations, elapsed, budget)` from
  `application/flows/base.py:14`. When it does not fit, record "audit failed,
  retry skipped" and keep the audited text.
- Test: first audit fails late in the budget; expect no retry and the note.

### E3 (S14). Prism research path (`PRISM_RESEARCHER_ENABLED`)
- Where: `application/flows/research_phases.py:42-63`;
  `phases/_shared.py:473-478`; `phases/_universal.py:223`;
  `application/flows/prism_research.py:336-337`.
- Fix: for a research run drop the "[N] inline / ## Sources" sentence from the
  Prism block, so one citation rule remains; do not backfill
  `web_discovery_results` when the Prism block is present, or pass the
  citations through `vet_results` first; wrap `problem` with
  `_wrap_user_input` and the sources with `_wrap_external_content` in the
  planner prompt.
- Test: flag on; the synthesis prompt contains one citation rule and the
  source list once.

---

## 8. Checks after all packages

1. All gates of section 0.2 on the merged result.
2. Read the two drivers side by side once more and list the steps each runs,
   in order. They must match; put the list in the last PR description.
3. Update `CHANGELOG.md` and, if ratchet counts moved, the limits in
   `test.yml`, the ratchet scripts and the table in `CLAUDE.md` (they must
   agree).
4. Not covered by this plan, list as follow-ups: sandbox isolation for the PoT
   path (not audited), the UI's handling of the changed frames, a live run per
   method with real providers, the real-Docker sandbox timeout.

## 9. Finding index

| Id | Title | Package |
|---|---|---|
| 1 | Coding request cut to 500 characters | C1 |
| 2 | Article brief cut to 300 characters | C2 |
| 3 | Web driver attaches files before the pivot | D1 |
| 4 | One accented letter picks the wrong language | C4 |
| 5 | Numeric answer crashes Synthesis | A1 |
| 6 | Seven flows finish "completed" with no answer | B1 |
| 7 | Empty replies pass critical first phases | A2 |
| 8 | Delphi converges without a quorum | B3 |
| 9 | Iterative Critique returns a rejected draft | B5 |
| 10 | Placeholder ships as a code file | B6 |
| 11 | Phases on the 90 s default timeout | C3 |
| 12 | User id and file ids in prompts | D2 |
| 13 | `state.method` set only for articles | D3 |
| 14 | Translate-in never uses DeepL | D4 |
| 15 | Translated answers cut at 4096 tokens | D5 |
| 16 | Direct answers ignore uploads and failures | D6 |
| 17 | `null` where a list is expected | A3 |
| 18 | `--sequential` and `--top-k` do nothing | D8 |
| 19 | Qualitative Delphi shows "Median: None" | A4 |
| 20 | One failed call throws away finished work | B7 |
| S1 | Coding never states the reply language | C5 |
| S2 | Unfenced text in prompts; rewrite may add URLs | C6 |
| S3 | Follow-up turns lose history (IC, Self-Refine) | C7 |
| S4 | Web-search route silent fallback | D7 |
| S5 | Egress rewrite after the answer was sent | D9 |
| S6 | SoT completes when all solves failed | B2 |
| S7 | Delphi dissent for an absent expert | B4 |
| S8 | Stale "not ranked" warning | B8 |
| S9 | String `queries` becomes letter searches | A5 |
| S10 | Self-Refine drops string flaws | A6 |
| S11 | Debate null or missing rebuttal | A7 |
| S12 | Spend outside the executor escapes caps | D10 |
| S13 | Article adapter state; Final Audit retry | E1, E2 |
| S14 | Prism research path | E3 |

Evidence level: the cited code for findings 1 to 15, 18 and 19 was read on
`7d5ea101` by the auditing session. Findings 16, 17, 20 and all S-items rest
on the reviewers' reading (some were run offline by them). No test was run in
the audit.
