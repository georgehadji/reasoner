---
name: map-application
description: "Folder map of src/reasoner/application — CQRS application layer: ReasonerPipeline, orchestrator, per-method workflow flows and phase logic, command/query handlers, event bus, application ports, and ~60 services (adaptive routing, billing, credits, metering, serializers, renderers). Use when changing pipeline behavior, adding a reasoning flow, or touching any service."
folders:
  - src/reasoner/application
---

# src/reasoner/application — Folder Map

**Purpose:** The use-case layer. Owns pipeline orchestration (`pipeline.py`, `orchestrator.py`), one `WorkflowStrategy` per reasoning method (`flows/`), CQRS commands/queries/handlers, the domain event bus, application-side ports, and the service layer everything else calls. Depends on `domain/` and `core/` only — never on `infrastructure/` or `api/`.

## Root

| File | What it does |
|------|--------------|
| `__init__.py` | Package marker. |
| `pipeline.py` (35KB) | `ReasonerPipeline` — strategy-based orchestrator composed via `flow_factory` + `LLMExecutor` (not mixins). `timed`, `TOKEN_OPTIMIZATION`, `USE_PHASE_SUBAGENTS`. The real implementation; repo-root `pipeline.py` is a shim. |
| `orchestrator.py` (21KB) | `PipelineOrchestrator` — single entry point used by SSE, CLI, and tests. Preflight (HyperGate + preset resolution) produces `PreflightDecision`, then runs. |

## flows/ — one WorkflowStrategy per method, plus its phase logic

Convention: `<method>.py` holds the strategy class (phase sequence); `<method>_phases.py` holds the `run_*_phase` functions it calls.

| File | What it does |
|------|--------------|
| `base.py` | `WorkflowStrategy`, `PhaseStep`, `WorkflowServices` interfaces, plus `require_survivors()`: a fan-out phase whose every call failed raises `PhaseError` so `critical` can end the run. |
| `factory.py` | `WorkflowFactory` — method name to strategy. |
| `runner.py` | `WorkflowRunner` — executes a strategy with retry/robustness. |
| `services.py` | `PipelineWorkflowServices` — concrete service bundle handed to flows. |
| `multi_perspective.py` / `perspective_phases.py` | Default orchestrated method: perspectives, critique, stress test, hallucination-keyword guard. |
| `debate.py` / `debate_phases.py` | Opening, rebuttal, cross-examine, judge, evidence search. |
| `jury.py` / `jury_phases.py` | Generate, critique, verify + meta-eval, weighted ranking, recovery path. |
| `delphi.py` / `delphi_phases.py` | Round 1, aggregation, round 2, convergence, dissent. |
| `dialectical.py` / `dialectical_phases.py` (23KB) | Six strategies in one module: Scientific, Socratic, Pre-Mortem, Bayesian, Dialectical, Analogical. |
| `cognitive.py` / `cognitive_phases.py` (19KB) | CoVE, SoT, ToT, PoT, Self-Discover strategies and phases. |
| `research.py` / `research_phases.py` | Web-grounded research flow. |
| `prism_research.py` | Iterative tool-calling researcher (Prism loop): web search, scrape, uploads search, citation ranking. |
| `brainstorming.py` / `brainstorming_phases.py` | Verbalized-Sampling generate, cluster, develop, synthesis, plus prior-art search. |
| `coding.py` / `coding_phases.py` | Spec, generate, review, tests, plus library and CVE search. |
| `writing.py` / `writing_phases.py` | Source retrieval, outline, draft, fact-check, assemble. |
| `article.py` / `article_phases.py` | Article pipeline: retrieval, outline, draft, adversarial verify, structure. |
| `article_adapters.py` (23KB) | Bridges the immutable article `Context` domain to the mutable `PipelineState` phases. |
| `iterative_critique.py` / `iterative_critique_phases.py` | Generator/critic adversarial loop with `check_convergence`, `MAX_ROUNDS`, stalemate detection. |
| `self_refine.py` | One model (`expert_1`) drafts, self-scores 0-10 and revises until `SR_TARGET_SCORE` (9); `stop_reason`, `effective_score` cap, time budget; state in `self_refine_state`. |
| `augmentation.py` | Shared pre-processing: runs debate + iterative critique in parallel for deep/abstract questions, with caching. |
| `search_phases.py` (25KB) | Context vetting, result vetting, deep read, evidence validation, YouTube enrichment. Vetting fails closed (`vetting_unverified`, quality `partial`); a deep-read page the injection guard rejects is dropped (`deep_read_rejected`). |
| `synthesis_phase.py` | `run_synthesis_phase` — final synthesis. |
| `language_probe_phase.py` | Cross-lingual probe: re-runs synthesis in the native language and judges the delta. |
| `egress_rewrite_phase.py` | Layer B statistical rewrite of synthesis output (watermark scrubbing), gated by `EgressPolicy`. |

## commands/, queries/, handlers/, event_bus/

| File | What it does |
|------|--------------|
| `commands/__init__.py` | Command DTOs: `RunPipelineCommand`, `ResumePipelineCommand`, `StopPipelineCommand`, `ExecuteWidgetCommand`, `StoreMemoryCommand`, and more. |
| `queries/__init__.py` | Query DTOs: `GetPipelineStatusQuery`, `ListPipelinesQuery`, `GetHistoryQuery`, widget queries. |
| `queries/get_harness_scorecard.py` | Read-only harness scorecard query + handler. |
| `handlers/handlers.py` (20KB) | All command/query handlers: `RunPipelineCommandHandler`, `ResumePipelineCommandHandler`, `StopPipelineCommandHandler`, `ExecuteWidgetCommandHandler`, status/history handlers, `PipelineExecutionPort`. |
| `event_bus/bus.py` (19KB) | `EventBus` with subscribers, retries, rotating dead-letter file, `get_event_bus`, tracking helpers. |

## ports/ (application-side ports)

Ports that infrastructure implements live in `core/ports/` (audit 8 WS1-8): auth, billing, billing dead-letter, email, quota and pipeline ownership.

| File | Port |
|------|------|
| `run_outcome.py` | `RunOutcome` (`completed` / `cancelled` / `failed` / `rejected`) — what `PipelineExecutionPort.execute_run` returns; the command handler matches on it. |
| `user_data.py` | `UserDataStore` — `name`, `export(user_id)`, `erase(user_id)`; one place a user's data lives (DAT-10/11). |
| `history.py` | `HistoryRepository` — a user's run history, every operation scoped to one owner (PER-12). |
| `service_protocols.py` | Protocols for `PresetService`, `PipelineService`, `SearchService`, neuro client, telemetry store. |

## services/ — pipeline, presets, output

| File | What it does |
|------|--------------|
| `pipeline_service.py` (34KB) | `PipelineService` (create/manage `ReasonerPipeline`) + `PipelineSerializationService`. |
| `preset_service.py` | Preset resolution, routing validation, router construction. |
| `search_service.py` | Web discovery, search, context vetting, result cache. |
| `serializers.py` (31KB) | SSE serialization for phases 2-4 (`_ser_2`, `_ser_3`, `_ser_4`) plus method-specific variants; re-exports `serializers_synthesis`. **The SSE contract with the frontend.** |
| `serializers_synthesis.py` | `_ser_5`, `_ser_synthesis` and their helpers (citations, run extras, egress rewrite, cross-language), plus the shared `_get_v` reader. |
| `renderers/__init__.py` | `RendererService` + `RenderStrategy` registry. |
| `renderers/_shared.py` (15KB) | Shared terminal/JSON rendering, `MethodType`, preset-to-method constants. |
| `renderers/_render_*.py` (16 files) | One renderer per method: multi_perspective, debate, jury, research, scientific, socratic, pre_mortem, bayesian, dialectical, analogical, delphi, cove, sot, tot, pot, self_discover. |

## services/ — ACR adaptive routing

| File | What it does |
|------|--------------|
| `adaptive_routing.py` (17KB) | `AdaptiveRoutingService` — wires capability registry + scorer + constraints into a `RoutingPlan`; `ACRSelectionLog`. With a Phase 6 learner: `RoutingPlan.learning_suggestion` in every mode, applied only in `adaptive` and only if `check_learned_assignment` passes. |
| `online_learning.py` | ACR Phase 6, application side: `RunCallRecorder` (buffers a run's calls on its router), `run_arm_events` (one reward event per alias/role arm from calls + critique/stress results), `suggest_generator_routing`, `learn_from_run` (postflight, background task). Depends on `core/ports/online_learning_port` only. |
| `utility_scorer.py` | Utility score per (model, task): capability match, quality history, cost; cold-start default. |
| `constraint_resolver.py` | Finds the best valid role-to-model assignment under all constraints. |
| `role_requirements.py` (16KB) | Default capability-weight vectors per pipeline role. |

## services/ — harness scorecard & evolution

| File | What it does |
|------|--------------|
| `scorecard_service.py` | Aggregates telemetry into harness-level metrics (read model). |
| `harness_guard.py` | Invariant validation for mutations; `get_model_lab`, `check_mutation_invariants`. |
| `evidence_service.py` | Epistemic label promotion: `StandardPolicy`, `HighStakesPolicy` (VERIFIED needs a PRIMARY source), `reconcile_labels`. |
| `stakes_service.py` | `detect_stakes`, `stakes_mode`, `keep_out_of_memory` (health runs never reach Neuro), `resolve_jurisdiction`/`scope_for`, `missing_facts`/`stakes_summary` (gate preview). |
| `answerability.py` | Pure `assess_answerability`: answer / answer_with_caveats / refer from unverified-claim share, audit flags and critic split. Thresholds in `constants_limits.py` are provisional. Applied by `ReasonerPipeline._assess_answerability` on active high-stakes runs. |

## services/ — billing, quota, auth, metering

| File | What it does |
|------|--------------|
| `credit_service.py` | Prepaid credit orchestration; a run may only start when the balance covers it. |
| `run_metering.py` | `metered()` wrapper: post-paid settlement from the terminal `done` frame; `SettlementSink`, `RunObserver`, `reserve_run_budget`. |
| `spend_limit_service.py` | Resolves and applies per-tier LLM spend ceilings; `SpendRejection`, pre-run estimates. |
| `anonymous_trial_policy.py` | Daily spend cap for anonymous runs that bypass the credit ledger. |
| `quota_service.py` | Per-tier query quotas. |
| `billing_service.py` | Checkout, portal, webhook sync. Passes each event's own time (`event_time`) so repository writes apply in event order; a stale write skips its quota sync. |
| `api_key_service.py` | Mint/list/revoke/authenticate user API keys; scope-ceiling rules. |
| `idempotency.py` | `register_run` — `client_run_id` as duplicate guard and credit idempotency key. |
| `ws_ticket.py` | Short-lived single-use WebSocket tickets (HMAC with embedded expiry). |
| `notification_subscriber.py` | EventBus subscriber sending transactional email on critical SaaS events. |
| `data_eraser.py` | `UserDataEraser` / `UserDataExporter`: run one ordered sequence of `UserDataStore`s (export is all-or-nothing, erase is best-effort per store with a receipt `{status, erased, failed}`) (DAT-10/11). |

## services/ — misc

| File | What it does |
|------|--------------|
| `gate_service.py` | `decide_route` — HyperGate decision shared by HTTP and MCP. |
| `estimate_service.py` | `estimate_cost`, `estimate_image_cost`. |
| `health_service.py` | `check_health` shared by HTTP and MCP. |
| `agent_results.py` | Builds one aggregated JSON result from a decoded SSE stream (`/api/agent/run/sync`). |
| `tool_schema.py` | Function-calling tool definitions projected from the request models (Anthropic + OpenAI formats). |
| `suggestions.py` | Smart search suggestions from partial queries. |
| `prism_classifier.py` | Query classifier ported from Prism. |
| `sensitivity_service.py` | Fast keyword/regex sensitivity classifier for the cross-lingual probe. |
| `egress_policy.py` | Resolves the effective watermark/provenance policy (request flag beats settings). |
| `watermark_service.py` | Facade over Layer A text scrubbing and image-metadata scrubbing. |
| `compaction_service.py` | Decides when to compact the event store; nightly loop. |
| `deadletter_replay_service.py` | Admin inspect/replay of dead-letter events. |
| `event_emission_service.py` | Domain event publishing for pipeline execution, kept out of `PipelineState`. |

## Key entry points & gotchas

- Adding a reasoning method touches six places: prompts in `phases/`, a `<method>.py` strategy plus `<method>_phases.py` here, registration in `flows/factory.py`, presets in `domain/preset_registry.py`, a renderer in `services/renderers/`, and serializer support in `services/serializers.py`.
- `serializers.py` defines what the frontend receives — any field change there is a frontend-visible change.
- Services must not import `infrastructure` directly; consume the ports injected at startup.
- `orchestrator.py` and `services/preset_service.py` use `core/ports/model_registry_port.py`, injected via `set_model_registry_port()` in `api/__init__.py`, `main.py`, `headless.py`. Do not reintroduce a direct registry import — import-linter will fail.
- Billing is post-paid off the terminal SSE `done` frame: a new run entry point that skips `run_metering.metered()` runs unbilled.
