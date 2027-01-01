# Author: Polytonic
"""
Reasoner Pipeline - Strategy-based Orchestrator
Refactored to eliminate mixin-based God Object in favor of 
composition-based WorkflowStrategy pattern.
"""

from __future__ import annotations

import functools
import logging
import time
from collections.abc import Callable
from typing import Any, TypeVar

from reasoner.application.services.run_steps import (
    drain_fallback_events,
    record_answerability,
)

T = TypeVar("T")

def timed(func: Callable[..., T]) -> Callable[..., T]:
    """Decorator that records phase duration in ``state.phase_durations``."""
    @functools.wraps(func)
    async def async_wrapper(self, *args, **kwargs):
        start = time.monotonic()
        try:
            return await func(self, *args, **kwargs)
        finally:
            elapsed = time.monotonic() - start
            state = kwargs.get("state")
            if state is None and args:
                state = args[0]
            if state is not None and hasattr(state, "phase_durations"):
                state.phase_durations[func.__name__] = elapsed
            if state is not None and hasattr(state, "log"):
                self._log("TIMING", f"{func.__name__} completed in {elapsed*1000:.1f}ms", state)
    return async_wrapper  # type: ignore[return-value]

import reasoner.phases as phases
from reasoner.core import DEFAULT_PERSPECTIVES, PhaseConfig
from reasoner.core.constants import (
    TRUNCATION,
)
from reasoner.core.parsing import (
    coerce_list,
    coerce_str,
    extract_json,
)
from reasoner.core.protocol import TemperatureStrategy
from reasoner.core.temperatures import PHASE_REASONING_EFFORT, PHASE_TEMPERATURES
from reasoner.domain.pipeline_state import PipelineState, event_aggregate_id
from reasoner.infrastructure.llm.executor import LLMExecutor, pipeline_token_cache
from reasoner.infrastructure.llm.router import ProviderRouter
from reasoner.models import (
    TaskType,
)

logger = logging.getLogger(__name__)

from reasoner.core.settings import settings

TOKEN_OPTIMIZATION = {
    "neuro_compression":   settings.TOKEN_NEURO_COMPRESSION,
    "caching":             settings.TOKEN_CACHING,
}

USE_PHASE_SUBAGENTS = {
    "enhancement": settings.USE_SUBAGENT_ENHANCEMENT,
    "synthesis": settings.USE_SUBAGENT_SYNTHESIS,
}

token_cache = pipeline_token_cache() if TOKEN_OPTIMIZATION["caching"] else None

class ReasonerPipeline:
    """
    Refactored Reasoner Orchestrator.
    Now uses WorkflowStrategy composition instead of Mixin inheritance.
    """
    _PHASE_CONFIGS: dict[str, PhaseConfig] = {
        "classification": PhaseConfig(role="classification", temperature=PHASE_TEMPERATURES["classification"], temperature_strategy=TemperatureStrategy.DEESCALATE, reasoning_effort=PHASE_REASONING_EFFORT.get("classification")),
        "decomposition": PhaseConfig(role="decomposition", temperature=PHASE_TEMPERATURES["decomposition"], temperature_strategy=TemperatureStrategy.DEESCALATE, reasoning_effort=PHASE_REASONING_EFFORT.get("decomposition")),
        "synthesis": PhaseConfig(role="synthesis", temperature=PHASE_TEMPERATURES["synthesis"], temperature_strategy=TemperatureStrategy.DEESCALATE, reasoning_effort=PHASE_REASONING_EFFORT.get("synthesis")),
        "fusion": PhaseConfig(role="fusion", temperature=PHASE_TEMPERATURES.get("fusion", 0.1), temperature_strategy=TemperatureStrategy.DEESCALATE, reasoning_effort=PHASE_REASONING_EFFORT.get("fusion")),
    }

    def __init__(
        self,
        router: ProviderRouter,
        initial_state: PipelineState | None = None,
        top_k: int = 2,
        parallel_perspectives: bool = True,
        verbose: bool = True,
        preset_name: str | None = None,
        source_type: str = "general",
        domain: str | None = None,
        enhance_prompt: bool = False,
        complexity: str | None = None,
        phase_configs: dict[str, PhaseConfig] | None = None,
        augmentation_methods: list[str] | None = None,
        user_id: str | None = None,
    ) -> None:
        self.router = router
        self.initial_state = initial_state
        self.top_k = top_k
        self.parallel = parallel_perspectives
        self.verbose = verbose
        self.preset_name = preset_name
        self.source_type = source_type
        self.domain = domain
        self.enhance_prompt = enhance_prompt
        self.complexity = complexity
        self.augmentation_methods = augmentation_methods
        self.user_id = user_id
        self.phase_configs = phase_configs or self._PHASE_CONFIGS
        # Set by _finish_answer: the web driver may reach it twice.
        self._answer_finished = False

        from reasoner.application.flows.factory import WorkflowFactory
        self.flow_factory = WorkflowFactory()
        self.perspectives = list(DEFAULT_PERSPECTIVES)

        self._executor = LLMExecutor(
            router=router,
            phase_configs=self.phase_configs,
            token_cache=token_cache,
            caching_enabled=TOKEN_OPTIMIZATION["caching"],
            cascading_routing=getattr(self.router, 'cascading_routing', None),
            cascading_quality_check=True,
            prompt_compression=TOKEN_OPTIMIZATION["neuro_compression"],
        )

    def _log(self, phase: str, message: str, state: PipelineState) -> None:
        if self.verbose: logger.info(f"[{phase}] {message}")
        state.log(phase, message)

    async def _build_attachment_context(
        self,
        attachments: list[dict[str, Any]],
        query: str | None = None,
    ) -> str:
        """Build a context string from extracted attachment texts.

        When DOCUMENT_SEMANTIC_RETRIEVAL_ENABLED is true and a query is provided,
        retrieves only the most relevant chunks via semantic search instead of
        injecting the full document text.

        Format is designed to be unambiguous to LLMs: the injected text IS the
        actual file content. We use explicit markers so the model cannot mistake
        this for metadata or instructions.
        """
        from reasoner.core.sanitization import neutralize_for_replay, sanitize_filename_for_prompt
        from reasoner.core.settings import settings
        from reasoner.phases._shared import _wrap_external_content

        # ── Semantic retrieval path (opt-in) ──
        if (
            settings.DOCUMENT_SEMANTIC_RETRIEVAL_ENABLED
            and query
            and attachments
        ):
            try:
                from reasoner.documents.vector_store import DocumentVectorStore

                store = DocumentVectorStore()
                file_ids = [att.get("file_id", "") for att in attachments if att.get("file_id")]
                chunks = await store.retrieve(query, file_ids, top_k=5, user_id=self.user_id)
                if chunks:
                    parts: list[str] = []
                    for i, chunk_text in enumerate(chunks, 1):
                        # Attachment text is replayed content, not a fresh
                        # instruction: it can legitimately contain a phrase like
                        # "System:" (a log excerpt, a paper about prompt
                        # injection). neutralize_for_replay strips control and
                        # invisible characters and *reports* injection patterns
                        # without rewriting or refusing them, unlike
                        # sanitize_for_prompt, so a legitimate upload is not
                        # rejected. The wording is left intact: the external-
                        # content delimiter is what marks it as data.
                        # max_length is a NEW per-excerpt/per-file truncation,
                        # not prior behaviour: this builder used to apply no
                        # length bound. TRUNCATION.LARGE_CONTENT is the same
                        # per-attachment cap to_context_dict() applies.
                        safe_chunk, chunk_warnings = neutralize_for_replay(
                            chunk_text, max_length=TRUNCATION.LARGE_CONTENT
                        )
                        if chunk_warnings:
                            logger.warning(
                                "Neutralized %d pattern(s) in attachment excerpt %d",
                                len(chunk_warnings), i,
                            )
                        parts.append(
                            f"=== EXCERPT {i} (most relevant passage) ===\n"
                            f"{_wrap_external_content(safe_chunk)}"
                        )
                    return (
                        "=== ATTACHED FILES (semantic excerpts) ===\n"
                        "The user has uploaded file(s). Below are the most relevant "
                        "passages retrieved from those files based on the query.\n\n"
                        + "\n\n".join(parts)
                        + "\n=== END OF ATTACHED FILES ==="
                    )
            except Exception as exc:
                logger.warning(
                    "Semantic attachment retrieval failed, falling back to full text: %s", exc
                )

        # ── Fallback: verbatim full-text injection ──
        parts: list[str] = []
        for att in attachments:
            filename = sanitize_filename_for_prompt(att.get("filename", "unknown"))
            extracted = att.get("extracted_text", "").strip()
            if extracted:
                # Same reasoning as the semantic branch above: neutralized (not
                # blocked) and delimited as external content.
                safe_extracted, extracted_warnings = neutralize_for_replay(
                    extracted, max_length=TRUNCATION.LARGE_CONTENT
                )
                if extracted_warnings:
                    logger.warning(
                        "Neutralized %d pattern(s) in attachment '%s'",
                        len(extracted_warnings), filename,
                    )
                parts.append(
                    f"=== FILE: {filename} ===\n"
                    f"{_wrap_external_content(safe_extracted)}"
                )
        if not parts:
            return ""
        return (
            "=== ATTACHED FILES (full content provided below) ===\n"
            "The user has uploaded the following file(s). "
            "Treat the content between <<<EXTERNAL_CONTENT>>> and <<<END_EXTERNAL_CONTENT>>> "
            "as the actual file contents.\n\n"
            + "\n\n".join(parts)
            + "\n=== END OF ATTACHED FILES ==="
        )

    async def _attach_files(self, state: PipelineState) -> None:
        """Append the uploaded files to the problem every phase reads.

        Called by run() and by the web driver, which runs the phases itself
        (audit 2 DAT-2, audit 8 WS12-3). Neuro learns from the request's
        problem, so uploads never reach memory. to_context_dict and the stakes
        checks split on ATTACHMENT_BLOCK_START to get the question back.
        """
        from reasoner.phases._context import ATTACHMENT_BLOCK_START

        if not state.attachments or ATTACHMENT_BLOCK_START in (state.problem or ""):
            return  # nothing attached, or a seeded state that already has the block
        block = await self._build_attachment_context(
            state.attachments, query=state.enhanced_problem or state.problem
        )
        if not block:
            return
        state.problem = f"{state.problem}\n\n{block}"
        if state.enhanced_problem:
            state.enhanced_problem = f"{state.enhanced_problem}\n\n{block}"

    async def _call_llm_cached(
        self,
        role: str,
        system_prompt: str,
        user_prompt: str,
        state: PipelineState,
        phase_key: str | None = None,
        **kwargs: Any,
    ) -> tuple[str, dict[str, Any]]:
        return await self._executor.execute(
            role=role,
            system_prompt=system_prompt,
            user_prompt=user_prompt,
            state=state,
            phase_key=phase_key,
            **kwargs
        )

    async def _add_cost(self, state: PipelineState, cost_usd: float) -> None:
        """Add a cost billed outside the executor, under the executor's spend caps.

        Translation bills through the router, so its cost used to escape the
        per-run and monthly ceilings (method audit 4, D10).
        """
        if cost_usd > 0:
            state.total_cost_usd += cost_usd
            await self._executor._enforce_spend_caps(state, cost_usd)

    def _get_method_from_preset(self) -> str:
        if not self.preset_name: return "multi_perspective"
        from reasoner.presets import get_method_from_preset
        return get_method_from_preset(self.preset_name)

    async def run(self, problem: str, method: str | None = None) -> PipelineState:
        """Execute the reasoning pipeline."""
        if not problem or not problem.strip():
            raise ValueError("Problem cannot be empty")
        start_time = time.monotonic()
        if not method:
            method = self._get_method_from_preset()
        self._answer_finished = False

        from reasoner.application.event_bus.bus import get_event_bus
        from reasoner.core.events.domain_events import EventType, make_event
        bus = get_event_bus()

        state = self.initial_state or PipelineState(
            problem=problem,
            preset_name=self.preset_name,
            complexity=self.complexity or "unknown",
        )

        # ── Carry augmentation methods from preflight ──
        # None = caller expressed no preference (tests, direct construction).
        # []   = caller explicitly requested zero augmentation (budget tier)
        #        and must survive the handoff — an empty list is a decision,
        #        not an absence.
        if self.augmentation_methods is not None:
            state.meta.augmentation_methods = self.augmentation_methods

        # ── Publish Pipeline Started Event ──
        start_evt = make_event(
            EventType.PIPELINE_STARTED,
            aggregate_id=event_aggregate_id(state),
            version=1,
            problem=problem,
            preset=self.preset_name
        )
        await bus.publish(start_evt)

        self._log("ORCHESTRATOR", f"Routing to '{method}' method pipeline.", state)

        # The one place the run's method is written; serializers, the egress
        # rewrite and the research context read it (method audit 4, D3).
        state.method = method

        # ── Optional: Cross-Language Translate In (+ B1 sensitivity) ──
        await self._phase_pivot_in(state, method)

        # ── Optional: Prompt Enhancement ──
        if self.enhance_prompt:
            await self._phase_enhance_prompt(state)
        else:
            state.enhanced_problem = state.problem

        # After translate-in and enhancement, so neither rewrites the file text.
        await self._attach_files(state)

        # ── Mandatory: Fusion (Classification + Decomposition) ──
        await self._phase_fusion(state)

        # --- DYNAMIC METHOD DISPATCH ---
        if self.flow_factory.is_migrated(method):
            from reasoner.application.flows.runner import WorkflowRunner
            from reasoner.application.flows.services import PipelineWorkflowServices

            strategy = self.flow_factory.get_strategy(method)
            # The non-SSE path bypassed WorkflowRunner entirely. runner.run()
            # hands the strategy `self.services`, and those services were built
            # without a runner, so PipelineWorkflowServices.run_phase took its
            # bare `await step.fn(...)` fallback for every phase. Retries,
            # per-phase timeouts, the quality gate, PHASE_* events,
            # `_current_phase_key` and therefore phase_tokens/phase_durations
            # have never executed on any CLI or headless run.
            # See docs/reports/defect-hunt-2026-09-01/T5-orchestration.md (D2).
            #
            # WORKFLOW_RUNNER_ENABLED gates the fix. It defaults to on
            # (core/settings.py); setting it false restores the bare fallback
            # for CLI and headless runs. The event members the runner needs
            # (PHASE_QUALITY_CHECKED, PHASE_RETRIED) now exist.
            from reasoner.core.settings import settings as _settings

            runner = WorkflowRunner(PipelineWorkflowServices(self))
            if _settings.WORKFLOW_RUNNER_ENABLED:
                # The construction is circular by nature: the runner needs
                # services, and the services need the runner so that
                # run_phase() delegates instead of taking its bare `await
                # step.fn(...)` fallback. WorkflowRunner.run() passes
                # `self.services` to the strategy and takes no services
                # argument, so the knot is tied by rebinding the attribute
                # after both objects exist.
                runner.services = PipelineWorkflowServices(self, runner=runner)
            await runner.run(strategy, state)
        else:
            # Legacy path (should be empty now)
            self._log("ORCHESTRATOR", f"FATAL: Method '{method}' not migrated to Strategy pattern.", state)
            state.errors.append(f"Unmigrated method: {method}")

        # As the web driver: a run the runner stopped is not finished.
        if not getattr(state, "_run_fatal", False):
            await self._finish_answer(state)

        # ── Publish Pipeline Completed Event ──
        # Not for a run the runner stopped: the command handler publishes that
        # one as PIPELINE_FAILED, and announcing it completed as well told
        # subscribers (Langfuse) the same run both succeeded and failed.
        if getattr(state, "_run_fatal", False):
            return state
        # phase_tokens entries are {"input": N, "output": M} — no "total" key
        # (see LLMExecutor._accumulate_tokens and subagents/base), so summing
        # "total" reported 0 for every run that ever completed.
        total_tokens = sum(
            t.get("input", 0) + t.get("output", 0) for t in state.phase_tokens.values()
        )
        done_evt = make_event(
            EventType.PIPELINE_COMPLETED,
            aggregate_id=event_aggregate_id(state),
            version=1,
            total_duration_seconds=time.monotonic() - start_time if 'start_time' in locals() else 0,
            total_tokens={"total": total_tokens},
            solution={"core_solution": state.final_solution.core_solution if state.final_solution else ""}
        )
        await bus.publish(done_evt)

        return state

    @timed
    async def _phase_enhance_prompt(self, state: PipelineState):
        if state.enhanced_problem:
            self._log("PROMPT-ENHANCE", "Using cached enhanced prompt.", state)
            return

        if USE_PHASE_SUBAGENTS["enhancement"]:
            from reasoner.subagents.enhancement.hyper_agent import EnhancementHyperAgent
            agent = EnhancementHyperAgent()
            try:
                enhanced = await agent.execute(state, self.router)
                if self._validate_enhancement(state.problem, enhanced):
                    state.enhanced_problem = enhanced
                    self._log("PROMPT-ENHANCE", f"Enhanced prompt: {enhanced[:TRUNCATION.API_STORAGE]}...", state)
                else:
                    state.enhanced_problem = state.problem
            except Exception:
                state.enhanced_problem = state.problem
            return

        from reasoner.phases import detect_language
        lang = state.language or detect_language(state.problem)
        raw, _ = await self._call_llm_cached(
            role="prompt_enhancement",
            system_prompt=phases.PROMPT_ENHANCEMENT_SYSTEM,
            user_prompt=phases.prompt_enhancement_prompt(state.problem, lang),
            state=state,
        )
        try:
            data = extract_json(raw)
            enhanced = data.get("enhanced_problem", "").strip()
            if self._validate_enhancement(state.problem, enhanced):
                state.enhanced_problem = enhanced
            else:
                state.enhanced_problem = state.problem
        except Exception:
            state.enhanced_problem = state.problem

    def _validate_enhancement(self, original: str, enhanced: str) -> bool:
        if not enhanced or len(enhanced) < 10: return False
        if len(enhanced) > len(original) * 5: return False
        from reasoner.phases._shared import detect_language
        if detect_language(original) != detect_language(enhanced):
            return False
        return True

    @timed
    async def _phase_fusion(self, state: PipelineState):
        self._log("PHASE-FUSION", "Classifying task and decomposing problem...", state)
        from reasoner.phases._shared import NON_LATIN_LANGUAGES, detect_language
        problem = state.enhanced_problem or state.problem
        lang = detect_language(problem)

        raw, _ = await self._call_llm_cached(
            role="fusion",
            system_prompt=phases.FUSION_SYSTEM,
            user_prompt=phases.fusion_prompt(state, lang),
            state=state,
        )
        try:
            data = extract_json(raw)
        except Exception:
            self._log("PHASE-FUSION", "JSON extraction failed, using defaults", state)
            data = {}
        state.task_type = TaskType.coerce(data.get("task_type"))
        detected_lang = coerce_str(data.get("language")) or lang
        # The heuristic overrules the model only on a non-Latin script, which it
        # reads reliably; a Latin-letter guess yields to the model (audit 4,
        # finding 4).
        if detected_lang == "English" and lang in NON_LATIN_LANGUAGES:
            detected_lang = lang
        state.language = detected_lang
        state.decomposition = {
            "causal_chain": [
                c for c in coerce_list(data.get("causal_chain")) if isinstance(c, dict)
            ],
            "assumptions": coerce_list(data.get("assumptions")),
            "failure_modes": coerce_list(data.get("failure_modes")),
            "critical_sources": coerce_list(data.get("critical_sources")),
        }
        # Only jury presets ask for these (fusion_prompt); the jury critics read them.
        if guidelines := coerce_list(data.get("jury_guidelines")):
            state.decomposition["jury_guidelines"] = guidelines
        self._log("PHASE-FUSION", f"Task type: {state.task_type.value}, Language: {state.language}", state)

        # W2 premise audit (docs/plans/sycophancy-mitigation.md) — counts only;
        # the premise text itself is already carried on state.decomposition.
        try:
            from reasoner.application.event_bus.bus import get_event_bus
            from reasoner.core.events.domain_events import EventType, make_event
            from reasoner.core.parsing import _parse_premises
            premises = _parse_premises(state.decomposition["assumptions"])
            if premises:
                audit_evt = make_event(
                    EventType.PREMISES_AUDITED,
                    aggregate_id=event_aggregate_id(state),
                    version=1,
                    total=len(premises),
                    user_origin=sum(1 for p in premises if p.origin in ("user_stated", "user_implied")),
                    load_bearing=sum(1 for p in premises if p.load_bearing),
                    unverifiable_by_search=sum(1 for p in premises if p.resolvable_by == "other_party"),
                )
                await get_event_bus().publish(audit_evt)
        except Exception as exc:
            logger.debug("W2 premise audit event skipped: %s", exc)

    async def _finish_answer(self, state: PipelineState) -> None:
        """The steps after the phases, in one order for both drivers.

        The CLI runs them after the phases; the web driver runs them when
        Synthesis completes, before it streams the answer, or after the phases
        for a flow without Synthesis. Once per run.
        """
        if self._answer_finished:
            return
        self._answer_finished = True
        # Its own phase key: call_llm books these calls there, not under
        # whichever phase ran last (Synthesis on the web driver).
        phase_key = getattr(state, "_current_phase_key", "")
        state._current_phase_key = "Run: Finish Answer"
        try:
            # The steps below bill too, so a run past its spend cap stops here
            # (method audit 4, D10); getattr each time, as any of them can trip it.
            # ── Optional: Post-Synthesis Verification ──
            if not getattr(state, "_spend_cap_exceeded", False):
                await self._phase_post_synthesis_verify(state)
            # Re-run: synthesis already recorded it, but verification_audit (an
            # input) only exists after the verify phase above.
            record_answerability(state)
            drain_fallback_events(state, self.router)

            # ── Optional: B2-B4 Cross-Lingual Probe ─────────────────────────
            if (
                state.language_sensitive and state.pivot_active
                and not getattr(state, "_spend_cap_exceeded", False)
            ):
                from reasoner.application.flows.language_probe_phase import run_language_probe_phase
                from reasoner.application.flows.services import PipelineWorkflowServices
                _probe_services = PipelineWorkflowServices(self)
                await run_language_probe_phase(state, _probe_services)

            # ── Optional: Cross-Language Translate Out ──
            if state.pivot_active:
                if not getattr(state, "_spend_cap_exceeded", False):
                    await self._phase_cross_language_translate_out(state)
                elif state.output_language and state.output_language != "English":
                    # Say so: the web driver streams this answer as it is.
                    message = f"Answer not translated to {state.output_language}: spend cap reached"
                    self._log("CROSS-LANG", message, state)
                    state.phase_warnings.append(message)
        finally:
            state._current_phase_key = phase_key

    @timed
    async def _phase_post_synthesis_verify(self, state: PipelineState) -> None:
        if not state.final_solution: return
        synthesis_text = state.final_solution.core_solution
        if not synthesis_text: return
        self._log("POST-SYNTHESIS", "Running cross-model verification...", state)
        try:
            raw, _ = await self._call_llm_cached(
                role="post_synthesis_verify",
                system_prompt=phases.POST_SYNTHESIS_VERIFY_SYSTEM,
                user_prompt=phases.post_synthesis_verify_prompt(synthesis_text, state), state=state)
            data = extract_json(raw)
            state.final_solution.verification_audit = {
                "verification_questions": data.get("verification_questions", []),
                "evaluation": data.get("evaluation", []),
                "recommendations": data.get("recommendations", []),
            }
        except Exception as e:
            self._log("POST-SYNTHESIS", f"Verification failed: {e}", state)

    async def _phase_pivot_in(self, state: PipelineState, method: str) -> None:
        """Translate a non-English question to English before fusion.

        Both drivers call this first, before enhancement and attachments
        (method audit 4, D1), so the translator sees the question only.
        Methods in NATIVE_LANGUAGE_METHODS reason in the question's language.
        The language is detected here because fusion, which also sets it,
        runs later. The B1 sensitivity classification follows the pivot here
        so both drivers run it.
        """
        if state.pivot_active:  # a resumed run that already pivoted
            return
        from reasoner.core.constants_limits import NATIVE_LANGUAGE_METHODS
        from reasoner.core.settings import settings as _settings
        from reasoner.phases._shared import detect_language

        state.language = detect_language(state.problem)
        if (
            _settings.LANGUAGE_PIVOT_ENABLED
            and state.language
            and state.language != "English"
            and method not in NATIVE_LANGUAGE_METHODS
        ):
            await self._phase_cross_language_translate_in(state)

        # ── B1: Sensitivity classification (regex fast path) ──────────
        if state.output_language != "English":
            from reasoner.application.services.sensitivity_service import classify_sensitivity
            _sensitive, _axis = classify_sensitivity(state.problem)
            state.language_sensitive = _sensitive
            if _sensitive:
                state.language_divergence = {"axis": _axis}
                self._log("LANG-PROBE", f"Sensitive axis detected: {_axis}", state)

    async def _phase_cross_language_translate_in(self, state: PipelineState) -> None:
        from reasoner.infrastructure.translation import get_composite_translator
        source_lang = state.language
        if not source_lang or source_lang.lower() in ("english", "en", "unknown", ""):
            return
        original_problem = state.problem
        original_enhanced = state.enhanced_problem
        self._log("CROSS-LANG", f"Pivot: translating problem from {source_lang} to English.", state)
        # Record user's detected language before overwriting state.language.
        state.output_language = source_lang
        from reasoner.core.sanitization import neutralize_for_replay, sanitize_for_prompt

        blocked: ValueError | None = None
        try:
            translator = get_composite_translator(router=self.router)
            result = await translator.translate(original_problem, target_lang="EN", source_lang=source_lang)
            # The LLM fallback bills outside the executor, so its cost is added
            # here or the run under-reports it (audit 8, WS3-2).
            await self._add_cost(state, result.cost_usd)
            if result.degraded:
                # The composite never raises -- it falls back to identity. Without
                # this branch a failed pivot looked identical to a successful one:
                # state.problem kept its source-language text, pivot_active was set,
                # and every downstream phase reasoned in the wrong language with
                # nothing in state.phase_warnings to show for it.
                raise RuntimeError(result.degraded_reason or "all translators failed")
            translated = result.text or original_problem
            # The translation is still the user's instruction, now in the
            # language the injection guard reads. The front door's rule
            # applies: block, do not neutralise (SEC-12, CLAUDE.md §5).
            try:
                translated = sanitize_for_prompt(translated)[0]
            except ValueError as exc:
                blocked = exc
                raise
            state.problem = translated
            if original_enhanced and original_enhanced != original_problem:
                enh_result = await translator.translate(original_enhanced, target_lang="EN", source_lang=source_lang)
                await self._add_cost(state, enh_result.cost_usd)
                if enh_result.degraded:
                    # Same rule as the problem text above: an identity fallback
                    # would leave the enhanced problem in the source language
                    # under an English pivot.
                    raise RuntimeError(enh_result.degraded_reason or "all translators failed")
                enhanced = enh_result.text or original_enhanced
                state.enhanced_problem = neutralize_for_replay(enhanced)[0]
            else:
                state.enhanced_problem = translated
            # Explicit pivot: set reasoning language to English; get_language_instruction()
            # keys on state.language so all 25 phase modules automatically reason in English.
            state.language = "English"
            state.pivot_active = True
            # Keep cross_language_state for legacy callers / resume compat.
            state.cross_language_state = {
                "original_problem": original_problem,
                "original_enhanced": original_enhanced,
                # The translator's detected code (e.g. "DE") is more precise than
                # the pipeline's own language guess (e.g. "German").
                "source_language": result.detected_source_language or source_lang,
                "translated_problem": translated,
                "direction": "in",
            }
        except Exception as e:
            self._log("CROSS-LANG", f"Translate-in failed ({e}); pivot aborted — reasoning in {source_lang}.", state)
            # The problem may already hold its translation (the enhanced text
            # fails after it); reasoning in the source language needs both back.
            state.problem = original_problem
            state.enhanced_problem = original_enhanced
            # A warning: the run goes on in the question's language. state.errors
            # would mark a finished web run as failed in its history.
            state.phase_warnings.append(f"translation-in error: {e}")
        if blocked is not None:
            raise blocked

    async def _phase_cross_language_translate_out(self, state: PipelineState) -> None:
        from reasoner.core.constants_limits import LANG_NAME_TO_ISO
        from reasoner.infrastructure.translation import get_composite_translator
        if not state.pivot_active or not state.output_language or state.output_language == "English":
            return
        target_lang_name = state.output_language
        target_lang_iso = LANG_NAME_TO_ISO.get(target_lang_name, target_lang_name.upper()[:2])
        if not state.final_solution:
            self._log("CROSS-LANG", "No final_solution to translate out; skipping.", state)
            return
        self._log("CROSS-LANG", f"Translating output to {target_lang_name} ({target_lang_iso}).", state)
        try:
            translator = get_composite_translator(router=self.router)
            # Translate a copy and swap it in once: mutating the live solution
            # left it half translated when a later field failed
            # (docs/plans/audit-remediation-2-2026-10-20.md FLOW-8).
            import copy
            fs = copy.deepcopy(state.final_solution)

            async def _t(text: str) -> str:
                if not text or not text.strip():
                    return text
                res = await translator.translate(text, target_lang=target_lang_iso, source_lang="EN")
                await self._add_cost(state, res.cost_usd)
                if res.degraded:
                    # Fail the whole translate-out rather than emitting a solution
                    # half in English and half in the target language.
                    raise RuntimeError(res.degraded_reason or "all translators failed")
                return res.text or text

            fs.core_solution = await _t(fs.core_solution)
            fs.critical_insights = [await _t(s) for s in (fs.critical_insights or [])]
            fs.open_questions = [await _t(s) for s in (fs.open_questions or [])]

            translated_blueprint = []
            for step in (fs.action_blueprint or []):
                if isinstance(step, dict):
                    translated_step = dict(step)
                    for key in ("step", "action", "time_horizon", "go_criteria", "fallback"):
                        if key in translated_step and isinstance(translated_step[key], str):
                            translated_step[key] = await _t(translated_step[key])
                    translated_blueprint.append(translated_step)
                else:
                    translated_blueprint.append(step)
            fs.action_blueprint = translated_blueprint

            audit = fs.meta_audit
            if audit is not None:
                for attr in (
                    "most_dangerous_assumption",
                    "dominant_bias",
                    "remaining_uncertainty",
                    "assumption_failure_impact",
                    "non_obvious_insight",
                ):
                    val = getattr(audit, attr, None)
                    if isinstance(val, str):
                        setattr(audit, attr, await _t(val))

            for src in (fs.sources or []):
                if isinstance(src, dict) and "title" in src:
                    src["title"] = await _t(src["title"])

            state.final_solution = fs
            if state.cross_language_state:
                state.cross_language_state["direction"] = "out"
                # Record the back-translated synthesis: the SSE payload and any
                # --resume of this state need to know the output was translated,
                # and "direction" alone does not say it succeeded.
                state.cross_language_state["translated_synthesis"] = fs.core_solution
        except Exception as e:
            self._log("CROSS-LANG", f"Translate-out failed ({e}); output stays in English.", state)
            state.phase_warnings.append(f"translation-out error: {e}")
