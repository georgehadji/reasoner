"""Method audit 4, package D: drivers, translation, privacy, options.

One test (or two) per finding: 3, 12, 13, 14, 15, 16, 18, S4, S5, S12
(D1-D10). Providers, translators and the gate are stubbed, so
no model, search or network call is made. Plan:
docs/plans/method-audit-4-remediation-2026-12-15.md.
"""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from reasoner.domain.pipeline_state import PipelineState

pytestmark = pytest.mark.asyncio

_GREEK = "Πρέπει να αλλάξω δουλειά φέτος;"


# ── web driver harness ──────────────────────────────────────────────────────


class _Stream:
    """RunStream stand-in: frames go to a list, every other method is a no-op."""

    def __init__(self, *a, **k):
        self.frames: list = []
        self.calls: dict[str, AsyncMock] = {}

    async def emit(self, frame):
        self.frames.append(frame)

    def __getattr__(self, name):
        return self.calls.setdefault(name, AsyncMock())


async def _execute(monkeypatch, pipeline, state, preflight=None, on_phases=None, cancel_event=None):
    """Drive PipelineExecutionService.execute_run around a stubbed pipeline."""
    import reasoner.api.execution.pipeline as mod
    from reasoner.application.commands import RunPipelineCommand

    streams: list[_Stream] = []

    def _new_stream(*a, **k):
        streams.append(_Stream())
        return streams[-1]

    class _RunStore:
        async def add(self, run_id, user_id=None):
            return cancel_event or asyncio.Event()

        async def remove(self, run_id):
            return None

        async def is_cancelled(self, run_id):
            return False

    preflight = preflight or SimpleNamespace(
        action="pipeline", gate_reasoning=None, router=MagicMock(),
        effective_preset_name="multi-perspective-budget",
    )

    async def _settle(*a, **k):
        if preflight.action == "pipeline":
            return preflight, None
        return await _real_settle(*a, **k)

    _real_settle = mod._settle_preflight

    async def _run_phases(pipeline_, state_, *a):
        if on_phases:
            on_phases(state_)
        return True

    async def _tier(*a, **k):
        return SimpleNamespace(value="free")

    monkeypatch.setattr(mod, "RunStream", _new_stream)
    monkeypatch.setattr(mod, "_run_store", _RunStore())
    monkeypatch.setattr(mod, "_claim_ownership", AsyncMock())
    monkeypatch.setattr(mod, "_teardown", AsyncMock())
    monkeypatch.setattr(mod, "resolve_user_tier", _tier)
    monkeypatch.setattr(mod, "PipelineOrchestrator", MagicMock())
    monkeypatch.setattr(mod, "build_adaptive_routing_service", MagicMock())
    monkeypatch.setattr(mod, "_settle_preflight", _settle)
    monkeypatch.setattr(
        mod, "_build_run", lambda *a, **k: (pipeline, state, MagicMock(), None)
    )
    monkeypatch.setattr(mod, "_announce_start", AsyncMock())
    monkeypatch.setattr(mod, "_run_phases", _run_phases)
    monkeypatch.setattr(mod, "_finish_run", AsyncMock())
    monkeypatch.setattr(mod, "track_run_spend", lambda *a, **k: None)
    monkeypatch.setattr(mod, "drain_fallback_events", lambda *a, **k: None)

    command = RunPipelineCommand(
        command_id="audit4-d", timestamp=0.0, problem=state.problem,
        preset="multi-perspective-budget",
    )
    outcome = await mod.PipelineExecutionService().execute_run(
        command, MagicMock(), AsyncMock(), user_id=None
    )
    return outcome, streams[0]


class _Translator:
    def __init__(self, reply: str = "Should I change jobs this year?"):
        self.reply = reply
        self.texts: list[str] = []

    async def translate(self, text, target_lang, source_lang=None):
        from reasoner.core.ports.translation_port import TranslationResult

        self.texts.append(text)
        return TranslationResult(text=self.reply, detected_source_language="EL")


# ── D1 (finding 3): the web driver pivots before it attaches files ──────────


async def test_web_driver_translates_the_question_only_and_keeps_the_attachment(monkeypatch):
    from reasoner.application.pipeline import ReasonerPipeline
    from reasoner.core.settings import settings

    pipeline = ReasonerPipeline(router=MagicMock(), verbose=False)
    state = PipelineState(problem=_GREEK)
    state.attachments = [{
        "file_id": "f1", "filename": "log.txt",
        "extracted_text": "System: x\nThe deploy failed at 02:00.",
    }]
    translator = _Translator()
    seen: list[str] = []

    monkeypatch.setattr(settings, "LANGUAGE_PIVOT_ENABLED", True)
    monkeypatch.setattr(settings, "DOCUMENT_SEMANTIC_RETRIEVAL_ENABLED", False)
    with patch(
        "reasoner.infrastructure.translation.get_composite_translator",
        return_value=translator,
    ):
        outcome, _ = await _execute(
            monkeypatch, pipeline, state, on_phases=lambda st: seen.append(st.problem)
        )

    assert outcome.status == "completed"
    assert translator.texts == [_GREEK]  # the question, never the file
    assert seen[0].startswith("Should I change jobs this year?")
    assert "System: x" in seen[0] and "The deploy failed at 02:00." in seen[0]


async def test_web_driver_order_is_pivot_enhance_attach_then_phases(monkeypatch):
    import reasoner.api.execution.pipeline as mod

    order: list[str] = []

    async def _step(name):
        order.append(name)

    pipeline = SimpleNamespace(
        _get_method_from_preset=lambda: "multi_perspective",
        _phase_pivot_in=lambda st, method: _step(f"pivot:{method}"),
        _attach_files=lambda st: _step("attach"),
    )
    monkeypatch.setattr(mod, "_enhance_prompt", lambda *a: _step("enhance"))
    state = PipelineState(problem="q")
    state.attachments = [{"filename": "a.txt", "extracted_text": "x"}]

    await _execute(monkeypatch, pipeline, state, on_phases=lambda st: order.append("phases"))

    assert order == ["pivot:multi_perspective", "enhance", "attach", "phases"]


async def test_cli_driver_order_is_pivot_enhance_attach_then_fusion():
    from reasoner.application.pipeline import ReasonerPipeline

    class _StopError(Exception):
        pass

    order: list[str] = []

    def _rec(name, exc=None):
        async def fn(*a, **k):
            order.append(name)
            if exc:
                raise exc
        return fn

    pipeline = ReasonerPipeline(router=MagicMock(), verbose=False, enhance_prompt=True)
    with (
        patch.object(ReasonerPipeline, "_phase_pivot_in", _rec("pivot")),
        patch.object(ReasonerPipeline, "_phase_enhance_prompt", _rec("enhance")),
        patch.object(ReasonerPipeline, "_attach_files", _rec("attach")),
        patch.object(ReasonerPipeline, "_phase_fusion", _rec("fusion", _StopError())),
        pytest.raises(_StopError),
    ):
        await pipeline.run("q", method="multi_perspective")

    assert order == ["pivot", "enhance", "attach", "fusion"]


async def test_web_driver_blocked_translation_is_a_rejection(monkeypatch):
    async def _blocked(st, method):
        raise ValueError("Input blocked: potential prompt injection detected")

    pipeline = SimpleNamespace(
        _get_method_from_preset=lambda: "multi_perspective", _phase_pivot_in=_blocked,
    )
    outcome, stream = await _execute(monkeypatch, pipeline, PipelineState(problem="q"))

    assert outcome.status == "rejected"
    stream.calls["blocked"].assert_awaited_once()


async def test_a_stop_during_the_web_pivot_cancels_the_run(monkeypatch):
    """The pivot left the cancel-watched run task in D1; a Stop must still end it."""
    stop = asyncio.Event()
    reached: list[str] = []

    async def _slow_pivot(st, method):
        stop.set()  # the user presses Stop while the translator runs
        await asyncio.sleep(10)
        reached.append("translated")

    pipeline = SimpleNamespace(
        _get_method_from_preset=lambda: "multi_perspective", _phase_pivot_in=_slow_pivot,
    )
    outcome, stream = await asyncio.wait_for(
        _execute(
            monkeypatch, pipeline, PipelineState(problem="q"),
            on_phases=lambda st: reached.append("phases"), cancel_event=stop,
        ),
        timeout=5,
    )

    assert outcome.status == "cancelled"
    assert reached == []
    assert {"type": "cancelled", "message": "Pipeline stopped by user"} in stream.frames
    stream.calls["cancelled"].assert_awaited_once()


async def test_web_runs_honour_sequential_for_multi_perspective(monkeypatch):
    """--sequential reached only the CLI: the web forced parallel on the one
    flow that runs perspectives (D8)."""
    import reasoner.api.execution.pipeline as mod

    service = MagicMock()
    monkeypatch.setattr(mod, "PipelineService", lambda: service)
    monkeypatch.setattr(mod, "_seed_state", lambda *a: (PipelineState(problem="q"), None))
    req = SimpleNamespace(
        top_k=2, sequential=True, source_type="general", domain=None, enhance_prompt=False,
    )
    preflight = SimpleNamespace(
        effective_preset_name="multi-perspective-budget", router=MagicMock()
    )

    mod._build_run(req, preflight, None, None, None, "run-1")

    assert service.create_pipeline.call_args.kwargs["parallel_perspectives"] is False


# ── D2 (finding 12): no user id or file ids in prompts ─────────────────────


async def test_prism_ids_stay_out_of_the_synthesis_context():
    from reasoner.phases._context import to_context_dict

    state = PipelineState(problem="Summarise my uploads")
    state.method_state.set("prism", {"file_ids": ["f1-secret-file"], "owner_id": "user-123"})

    text = json.dumps(to_context_dict(state, phase="synthesis"), default=str)

    assert "user-123" not in text
    assert "f1-secret-file" not in text


# ── D3 (finding 13): both drivers write state.method ────────────────────────


async def test_web_driver_sets_the_method(monkeypatch):
    pipeline = SimpleNamespace(
        _get_method_from_preset=lambda: "research",
        _phase_pivot_in=lambda *a: asyncio.sleep(0),
    )
    state = PipelineState(problem="q")
    await _execute(monkeypatch, pipeline, state)
    assert state.method == "research"


async def test_cli_driver_sets_the_method():
    from reasoner.application.pipeline import ReasonerPipeline

    class _StopError(Exception):
        pass

    seen: list[str | None] = []

    async def _fusion(_self, st):
        seen.append(st.method)
        raise _StopError

    pipeline = ReasonerPipeline(router=MagicMock(), verbose=False, preset_name="research-budget")
    with patch.object(ReasonerPipeline, "_phase_fusion", _fusion), pytest.raises(_StopError):
        await pipeline.run("What changed in the EU AI Act this year?")

    assert seen == ["research"]


# ── D4 (finding 14): DeepL gets ISO codes ──────────────────────────────────


async def test_deepl_gets_iso_codes_for_language_names():
    from reasoner.infrastructure.translation.deepl_client import DeepLClient

    sent: list[dict] = []

    class _Http:
        async def post(self, url, data, headers):
            sent.append(data)
            return SimpleNamespace(
                status_code=200,
                json=lambda: {"translations": [{"text": "hi", "detected_source_language": "EL"}]},
            )

    client = DeepLClient(api_key="test-key:fx")
    client._client = _Http()
    await client.translate("γεια", target_lang="EN", source_lang="Greek")
    await client.translate("hi", target_lang="Greek", source_lang="EN")

    assert sent[0]["source_lang"] == "EL" and sent[0]["target_lang"] == "EN"
    assert sent[1]["target_lang"] == "EL"


def _solution(text: str):
    from reasoner.domain.core_types import FinalSolution

    return FinalSolution(
        core_solution=text, critical_insights=[], action_blueprint=[], open_questions=[],
        claim_labels={}, meta_audit=None,
    )


# ── D5 (finding 15): a truncated translation keeps the original ────────────


class _Router:
    def __init__(self, reply: str, finish_reason: str = "stop"):
        self.reply = reply
        self.finish_reason = finish_reason
        self.max_tokens: list[int] = []

    async def call(self, *, max_tokens, **kwargs):
        self.max_tokens.append(max_tokens)
        return self.reply, {"finish_reason": self.finish_reason, "cost_usd": 0.01}


async def test_a_truncated_llm_translation_is_degraded():
    from reasoner.infrastructure.translation.llm_translator import LLMTranslator

    original = "A long English answer. " * 200
    result = await LLMTranslator(_Router("Μια μεγάλη", "length")).translate(
        original, target_lang="EL", source_lang="EN"
    )

    assert result.degraded
    assert result.text == original
    assert result.cost_usd == 0.01


async def test_the_translation_budget_follows_the_input_length():
    from reasoner.core.constants_limits import PHASE_TOKEN_BUDGETS
    from reasoner.infrastructure.translation.llm_translator import LLMTranslator

    router = _Router("ok")
    translator = LLMTranslator(router)
    await translator.translate("short", target_lang="EL")
    await translator.translate("x" * 6_000, target_lang="EL")
    await translator.translate("x" * 30_000, target_lang="EL")
    await translator.translate("x" * 1_000_000, target_lang="EL")

    # Never below the old flat 4096: a 6,000-character English answer needs
    # more than 2,000 tokens in Greek.
    assert router.max_tokens == [4096, 4096, 15_000, PHASE_TOKEN_BUDGETS["synthesis"]]


async def test_translate_out_keeps_the_english_answer_when_truncated():
    from reasoner.application.pipeline import ReasonerPipeline
    from reasoner.infrastructure.translation.composite import CompositeTranslator
    from reasoner.infrastructure.translation.llm_translator import LLMTranslator

    pipeline = ReasonerPipeline(router=MagicMock(), verbose=False)
    state = PipelineState(problem="q")
    state.pivot_active = True
    state.output_language = "Greek"
    state.final_solution = _solution("The English answer.")
    composite = CompositeTranslator(deepl=None, llm=LLMTranslator(_Router("Η", "length")))

    with patch(
        "reasoner.infrastructure.translation.get_composite_translator", return_value=composite
    ):
        await pipeline._phase_cross_language_translate_out(state)

    assert state.final_solution.core_solution == "The English answer."
    assert any("translation-out error" in w for w in state.phase_warnings)


# ── D6 (finding 16): uploads run the pipeline; a failed direct answer fails ─


def _gate(action: str) -> SimpleNamespace:
    return SimpleNamespace(
        action=action, method=None, confidence=0.9, reasoning="", alternatives=None,
        augmentation_methods=None,
    )


async def _preflight(gate_action: str, **req_fields):
    from reasoner.application.orchestrator import PipelineOrchestrator

    svc = MagicMock()
    svc.resolve.return_value = ("auto-budget", True, "budget")
    svc.build_router.return_value = ("auto-budget", MagicMock(name="router"))
    orch = PipelineOrchestrator(preset_service=svc, pipeline_service=MagicMock())
    req = SimpleNamespace(problem="What is 2 + 2?", preset="auto-budget", **req_fields)
    with (
        patch.object(orch, "_recall_neuro_context", AsyncMock(return_value=[])),
        patch("reasoner.application.orchestrator.HyperGateAgent"),
        patch("reasoner.application.services.gate_service.build_hypergate_router"),
        patch(
            "reasoner.application.services.gate_service.run_gate_cached",
            AsyncMock(return_value=_gate(gate_action)),
        ),
    ):
        return await orch.preflight(req)


@pytest.mark.parametrize("gate_action", ["direct", "web_search"])
@pytest.mark.parametrize(
    "uploads", [{"attachments": [{"file_id": "f1"}]}, {"file_ids": ["f1"]}],
    ids=["attachments", "file_ids"],
)
async def test_a_request_with_uploads_runs_the_pipeline(gate_action, uploads):
    decision = await _preflight(gate_action, **uploads)
    assert decision.action == "pipeline"


async def test_without_uploads_the_gate_still_answers_directly():
    decision = await _preflight("direct")
    assert decision.action == "direct"


def _frame(data: dict) -> str:
    from reasoner.api.sse_utils import _event

    return _event(data)


@pytest.mark.parametrize(
    ("last", "status"),
    [
        ({"type": "done", "errors": ["RuntimeError: all providers failed"]}, "failed"),
        ({"type": "cancelled", "message": "Pipeline stopped by user"}, "cancelled"),
        ({"type": "done", "errors": []}, "answered"),
    ],
    ids=["failed", "cancelled", "answered"],
)
async def test_a_direct_answer_outcome_follows_its_last_frame(monkeypatch, last, status):
    import reasoner.api.execution.pipeline as mod

    async def _direct(*a, **k):
        yield _frame({"type": "start"})
        yield _frame(last)

    monkeypatch.setattr(mod, "_stream_direct_answer", _direct)
    monkeypatch.setattr(mod, "check_run_allowed", lambda *a, **k: None)
    preflight = SimpleNamespace(
        action="direct", gate_reasoning=None, router=MagicMock(),
        effective_preset_name="auto-budget", conversation_history=None,
        previous_synthesis="", turn_number=1,
    )

    async def _race(awaitable, cancel_event):
        return preflight  # the orchestrator is a MagicMock in _execute

    monkeypatch.setattr(mod, "race_cancel", _race)
    outcome, stream = await _execute(
        monkeypatch, SimpleNamespace(), PipelineState(problem="q"), preflight=preflight
    )

    assert outcome.status == status
    answered = stream.calls.get("answered")
    if status == "answered":
        answered.assert_awaited_once()
    else:
        assert answered is None or not answered.await_count  # no PIPELINE_COMPLETED
    if status == "failed":
        # A resumed pipeline must not stay `running` (closed by direct_failed).
        stream.calls["direct_failed"].assert_awaited_once()


async def test_a_frame_after_done_keeps_the_answer(monkeypatch):
    """The terminal frame decides, not whichever frame happens to come last."""
    import reasoner.api.execution.pipeline as mod

    async def _direct(*a, **k):
        yield _frame({"type": "start"})
        yield _frame({"type": "done", "errors": []})
        yield _frame({"type": "usage", "tokens": 12})
        yield ": keep-alive\n\n"

    monkeypatch.setattr(mod, "_stream_direct_answer", _direct)
    preflight = SimpleNamespace(
        action="direct", router=MagicMock(), conversation_history=None,
        previous_synthesis="", turn_number=1, effective_preset_name="auto-budget",
    )

    ended = await mod._answer_without_a_pipeline(
        preflight, SimpleNamespace(problem="q"), "run-1", None, _Stream()
    )

    assert ended == "answered"


# ── D7 (S4): the web-search route never answers from model memory ──────────


async def test_a_failed_search_model_falls_back_to_search_results(monkeypatch):
    from reasoner.api.execution import direct, web_search

    router = MagicMock()
    router.call = AsyncMock(return_value=("from memory", {}))

    def _no_search_model(model_id):
        raise RuntimeError("search model unavailable")

    async def _results(problem, run_id, cancel_event=None):
        yield _frame({"type": "start"})
        yield _frame({"type": "phase_complete", "phase": 0, "data": {"solution": "1. [a](u)"}})
        yield _frame({"type": "done", "errors": []})

    monkeypatch.setattr("reasoner.infrastructure.llm.registry.build_provider", _no_search_model)
    monkeypatch.setattr(web_search, "_stream_web_search_results", _results)

    frames = [
        json.loads(c.removeprefix("data: "))
        async for c in direct._stream_direct_answer(router, "news today?", "r1", web_search=True)
    ]

    router.call.assert_not_awaited()
    assert [f["type"] for f in frames].count("start") == 1
    assert frames[-1] == {"type": "done", "errors": []}
    assert frames[-2]["data"]["solution"] == "1. [a](u)"


async def test_a_failed_search_fallback_raises(monkeypatch):
    from reasoner.api.execution import direct, web_search

    def _no_search_model(model_id):
        raise RuntimeError("search model unavailable")

    async def _results(problem, run_id, cancel_event=None):
        raise RuntimeError("search provider down")
        yield  # pragma: no cover

    monkeypatch.setattr("reasoner.infrastructure.llm.registry.build_provider", _no_search_model)
    monkeypatch.setattr(web_search, "_stream_web_search_results", _results)

    with pytest.raises(RuntimeError, match="search provider down"):
        async for _ in direct._stream_direct_answer(MagicMock(), "q", "r1", web_search=True):
            pass


# ── D8 (finding 18): --top-k and --sequential reach the phases ─────────────


async def test_top_k_keeps_that_many_candidates():
    from reasoner.application.flows.perspective_phases import run_critique_phase
    from reasoner.domain.core_types import SolutionCandidate
    from reasoner.models import PerspectiveRegistry

    names = ("constructive", "destructive", "systemic", "minimalist")
    state = PipelineState(problem="Should we migrate to Postgres?")
    state.language = "English"
    state.candidates = [
        SolutionCandidate(
            perspective=PerspectiveRegistry.coerce(p), content=f"{p} plan",
            key_insights=[], model_used="",
        )
        for p in names
    ]
    reply = json.dumps({"scores": [
        {"perspective": p, "logical_consistency": 9 - i, "feasibility": 9,
         "novelty": 9, "completeness": 9}
        for i, p in enumerate(names)
    ]})

    async def _call_llm(*a, **k):
        return reply, {"model": "m"}

    services = SimpleNamespace(top_k=3, log=lambda *a, **k: None, call_llm=_call_llm)
    await run_critique_phase(state, services)

    assert len(state.top_candidates) == 3


async def test_parallel_false_runs_the_perspectives_one_after_another():
    from reasoner.application.flows.perspective_phases import run_perspectives_phase

    in_flight = 0
    overlap = 0

    async def _call_llm(role, **kwargs):
        nonlocal in_flight, overlap
        in_flight += 1
        overlap = max(overlap, in_flight)
        await asyncio.sleep(0.01)
        in_flight -= 1
        return json.dumps({"core_analysis": f"from {role}", "key_insights": []}), {
            "model": f"fake/{role}"
        }

    def _services(parallel: bool):
        router = SimpleNamespace(primary=SimpleNamespace(model="a/x"), routing_table={})
        return SimpleNamespace(
            parallel=parallel, router=router, log=lambda *a, **k: None, call_llm=_call_llm,
        )

    state = PipelineState(problem="Should we migrate to Postgres?")
    state.language = "English"
    await run_perspectives_phase(state, _services(False))
    sequential_overlap, overlap = overlap, 0
    await run_perspectives_phase(PipelineState(problem="q", language="English"), _services(True))

    assert len(state.candidates) >= 2
    assert sequential_overlap == 1
    assert overlap > 1


async def test_services_expose_the_run_options():
    from reasoner.application.flows.services import PipelineWorkflowServices

    pipeline = SimpleNamespace(parallel=False, top_k=3, router=MagicMock(), _executor=MagicMock())
    with patch.object(PipelineWorkflowServices, "_init_executor", lambda self: None):
        services = PipelineWorkflowServices(pipeline)

    assert services.parallel is False
    assert services.top_k == 3


# ── D10 (S12): spend outside the executor goes through the caps ─────────────


async def test_a_translation_cost_that_crosses_the_cap_halts_the_run():
    from reasoner.application.pipeline import ReasonerPipeline
    from reasoner.core.ports.translation_port import TranslationResult

    class _Costly(_Translator):
        async def translate(self, text, target_lang, source_lang=None):
            return TranslationResult(text="Should I?", detected_source_language="EL", cost_usd=0.5)

    pipeline = ReasonerPipeline(router=MagicMock(), verbose=False)
    state = PipelineState(problem=_GREEK)
    state.language = "Greek"
    state.spend_cap_per_run_usd = 0.1

    with patch(
        "reasoner.infrastructure.translation.get_composite_translator", return_value=_Costly()
    ):
        await pipeline._phase_cross_language_translate_in(state)

    assert state.total_cost_usd == pytest.approx(0.5)
    assert getattr(state, "_spend_cap_exceeded", False) is True
    assert state.spend_cap_hit == "per_run"


async def test_the_language_probe_cost_reaches_the_run_total():
    from reasoner.application.flows import language_probe_phase
    from reasoner.core.settings import settings
    state = PipelineState(problem="q")
    state.language_sensitive = True
    state.output_language = "Greek"
    state.pivot_active = True
    state.total_cost_usd = 1.0
    state.final_solution = _solution("English answer")

    async def _probe_synthesis(probe_state, services):
        probe_state.total_cost_usd += 0.25
        probe_state.final_solution = _solution("Ελληνική απάντηση")

    async def _judge(**kwargs):
        return json.dumps({"diverged": False, "reason": "same"}), {}

    services = SimpleNamespace(log=lambda *a, **k: None, call_llm=_judge)
    with (
        patch.object(settings, "LANGUAGE_PROBE_ENABLED", True),
        patch(
            "reasoner.application.flows.synthesis_phase.run_synthesis_phase", _probe_synthesis
        ),
    ):
        await language_probe_phase.run_language_probe_phase(state, services)

    assert state.total_cost_usd == pytest.approx(1.25)


async def test_cli_skips_billed_post_steps_after_the_cap():
    from reasoner.application.pipeline import ReasonerPipeline

    called: list[str] = []

    async def _rec_verify(_self, st):
        called.append("verify")

    async def _rec_out(_self, st):
        called.append("translate_out")

    async def _fusion(_self, st):
        pass

    class _Runner:
        def __init__(self, *a, **k):
            self.services = None

        async def run(self, strategy, st):
            st._spend_cap_exceeded = True

    pipeline = ReasonerPipeline(router=MagicMock(), verbose=False)

    async def _pivot(_self, st, method):
        st.pivot_active = True
        st.output_language = "Greek"

    with (
        patch.object(ReasonerPipeline, "_phase_pivot_in", _pivot),
        patch.object(ReasonerPipeline, "_phase_fusion", _fusion),
        patch.object(ReasonerPipeline, "_phase_post_synthesis_verify", _rec_verify),
        patch.object(ReasonerPipeline, "_phase_cross_language_translate_out", _rec_out),
        patch("reasoner.application.flows.runner.WorkflowRunner", _Runner),
    ):
        await pipeline.run("q", method="multi_perspective")

    assert called == []


async def test_the_plan_check_runs_before_a_direct_answer(monkeypatch):
    import reasoner.api.execution.pipeline as mod

    streamed: list[str] = []

    async def _direct(*a, **k):
        streamed.append("direct")
        yield _frame({"type": "done", "errors": []})

    rejection = SimpleNamespace(cap_type="monthly")
    monkeypatch.setattr(mod, "_stream_direct_answer", _direct)
    monkeypatch.setattr(mod, "check_run_allowed", lambda *a, **k: rejection)
    preflight = SimpleNamespace(
        action="direct", gate_reasoning=None, router=MagicMock(),
        effective_preset_name="auto-budget", conversation_history=None,
        previous_synthesis="", turn_number=1,
    )
    stream = _Stream()

    async def _preflight(*a, **k):
        return preflight

    orchestrator = SimpleNamespace(preflight=_preflight)
    result = await mod._settle_preflight(
        orchestrator, SimpleNamespace(problem="q"), None, None,
        SimpleNamespace(value="free"), "r1", asyncio.Event(), stream,
    )

    assert result == (None, "refused by plan limit (monthly)")
    assert streamed == []


# ── D9 (S5): the egress rewrite runs before the answer is streamed ──────────


def _layer_b_on(monkeypatch, rewrite):
    import reasoner.application.flows.egress_rewrite_phase as egress
    import reasoner.application.services.egress_policy as policy

    monkeypatch.setattr(
        policy, "resolve_egress_policy",
        lambda *a, **k: SimpleNamespace(layer_b_enabled=True),
    )
    monkeypatch.setattr(egress, "run_egress_rewrite_phase", rewrite)


def _strategy(*steps):
    return SimpleNamespace(get_phases=lambda state: list(steps))


async def test_the_streamed_answer_is_the_rewritten_answer(monkeypatch):
    from reasoner.api.execution.sse_observer import SseRunObserver
    from reasoner.application.flows.base import PhaseStep
    from reasoner.application.flows.runner import WorkflowRunner, resolve_phases
    from reasoner.application.services.serializers import _ser_egress_rewrite
    from reasoner.domain.core_types import FinalSolution

    budgets: list = []

    async def _rewrite(state, services, budget_s=None):
        budgets.append(budget_s)
        state.final_solution.core_solution = "Rewritten answer."
        state.meta.provenance_report = {"egress_rewrite": {"rewritten": True}}

    async def _synthesis(state, services):
        state.final_solution = FinalSolution(
            core_solution="Original answer.", critical_insights=[], action_blueprint=[],
            open_questions=[], claim_labels={}, meta_audit=None,
        )

    _layer_b_on(monkeypatch, _rewrite)
    state = PipelineState(problem="q")
    phases = resolve_phases(
        _strategy(PhaseStep(5, "Synthesis", _synthesis, lambda s: {}, critical=True)), state
    )
    assert [s.name for s in phases] == ["Synthesis", "Egress Rewrite"]

    stream = _Stream()
    emitter = MagicMock()
    emitter.pop_pending_events.return_value = []
    observer = SseRunObserver(stream, router=MagicMock(), emitter=emitter, preset_name="p")

    class _Pass:
        async def evaluate(self, name, state, attempt=1):
            return SimpleNamespace(score=9.0, passed=True, reason="ok", suggestions=[])

    runner = WorkflowRunner(MagicMock(), monitor=_Pass(), observer=observer)
    for step in phases:
        assert await runner.run_phase(step, state) is True

    streamed = " ".join(f["text"] for f in stream.frames if f.get("type") == "text_chunk")
    assert streamed == state.final_solution.core_solution == "Rewritten answer."
    assert len(budgets) == 1 and 0 < budgets[0] <= 120.0  # ran once, inside Synthesis
    assert _ser_egress_rewrite(state)["rewritten"] is True  # still reported


async def test_a_flow_without_synthesis_keeps_the_rewrite_as_its_own_step(monkeypatch):
    from reasoner.application.flows.base import PhaseStep
    from reasoner.application.flows.runner import resolve_phases

    async def _rewrite(state, services, budget_s=None):
        pass

    async def _generate(state, services):
        pass

    _layer_b_on(monkeypatch, _rewrite)
    phases = resolve_phases(
        _strategy(PhaseStep(3, "Generate", _generate, lambda s: {})), PipelineState(problem="q")
    )
    assert [s.name for s in phases] == ["Generate", "Egress Rewrite"]
    assert phases[0].fn is _generate
    assert phases[1].fn is _rewrite


async def test_the_rewrite_is_skipped_when_synthesis_left_no_time(monkeypatch):
    import reasoner.application.flows.egress_rewrite_phase as egress
    from reasoner.domain.core_types import FinalSolution

    monkeypatch.setattr(
        egress, "resolve_egress_policy", lambda: SimpleNamespace(layer_b_enabled=True)
    )
    services = MagicMock()
    services.call_llm = AsyncMock()
    state = PipelineState(problem="q")
    state.final_solution = FinalSolution(
        core_solution="An answer.", critical_insights=[], action_blueprint=[],
        open_questions=[], claim_labels={}, meta_audit=None,
    )

    await egress.run_egress_rewrite_phase(state, services, budget_s=-1.0)

    services.call_llm.assert_not_called()
    assert state.final_solution.core_solution == "An answer."
    report = state.meta.provenance_report["egress_rewrite"]
    assert report == {"rewritten": False, "rejected_reason": "no time left in the Synthesis step"}


def _rewrite_ready(monkeypatch, call_llm):
    import reasoner.application.flows.egress_rewrite_phase as egress
    import reasoner.core.ports.model_registry_port as registry
    from reasoner.domain.core_types import FinalSolution

    monkeypatch.setattr(
        egress, "resolve_egress_policy",
        lambda: SimpleNamespace(layer_b_enabled=True, layer_b_strategy="paraphrase"),
    )
    monkeypatch.setattr(egress, "select_rewrite_model", lambda origin: "peer-model")
    monkeypatch.setattr(registry, "get_model_registry_port", lambda: MagicMock())
    services = MagicMock()
    services.call_llm = call_llm
    state = PipelineState(problem="q")
    state.final_solution = FinalSolution(
        core_solution="An answer.", critical_insights=[], action_blueprint=[],
        open_questions=[], claim_labels={}, meta_audit=None,
    )
    return egress, services, state


@pytest.mark.parametrize("budget_s", [None, 60.0])
async def test_a_provider_timeout_keeps_the_answer_and_is_not_called_a_budget_timeout(
    monkeypatch, budget_s
):
    egress, services, state = _rewrite_ready(
        monkeypatch, AsyncMock(side_effect=TimeoutError("read timed out"))
    )

    await egress.run_egress_rewrite_phase(state, services, budget_s=budget_s)

    assert state.final_solution.core_solution == "An answer."
    report = state.meta.provenance_report["egress_rewrite"]
    assert report["rejected_reason"] == "rewrite call failed: read timed out"


async def test_a_rewrite_past_its_budget_keeps_the_answer(monkeypatch):
    async def _slow(**kwargs):
        await asyncio.sleep(5)

    egress, services, state = _rewrite_ready(monkeypatch, _slow)

    await egress.run_egress_rewrite_phase(state, services, budget_s=0.01)

    assert state.final_solution.core_solution == "An answer."
    report = state.meta.provenance_report["egress_rewrite"]
    assert report["rejected_reason"] == "rewrite call timed out after 0s"


def _synthesis_with_rewrite(rewrite):
    from reasoner.application.flows.base import PhaseStep
    from reasoner.application.flows.runner import _with_egress_rewrite
    from reasoner.domain.core_types import FinalSolution

    async def _synthesis(state, services):
        state.final_solution = FinalSolution(
            core_solution="Original answer.", critical_insights=[], action_blueprint=[],
            open_questions=[], claim_labels={}, meta_audit=None,
        )

    step = PhaseStep(5, "Synthesis", _synthesis, lambda s: {}, critical=True)
    return _with_egress_rewrite(step, rewrite, "Phase 5.5: Egress Rewrite")


async def test_the_rewrite_runs_under_its_own_phase_key():
    # call_llm reads the phase key: it books tokens under it and adds that
    # phase's quality-retry hint, so the Synthesis hint must not reach the rewrite.
    seen: list = []

    async def _rewrite(state, services, budget_s=None):
        seen.append(state._current_phase_key)

    state = PipelineState(problem="q")
    state._current_phase_key = "Phase 5: Synthesis"
    state.quality_hints["Synthesis"] = "Be more specific."

    await _synthesis_with_rewrite(_rewrite).fn(state, MagicMock())

    assert seen == ["Phase 5.5: Egress Rewrite"]
    assert state._current_phase_key == "Phase 5: Synthesis"


async def test_a_failing_rewrite_does_not_fail_synthesis():
    async def _rewrite(state, services, budget_s=None):
        raise ValueError("unknown strategy")

    state = PipelineState(problem="q")
    state._current_phase_key = "Phase 5: Synthesis"

    await _synthesis_with_rewrite(_rewrite).fn(state, MagicMock())

    assert state.final_solution.core_solution == "Original answer."
    assert state._current_phase_key == "Phase 5: Synthesis"
    report = state.meta.provenance_report["egress_rewrite"]
    assert report == {"rewritten": False, "rejected_reason": "rewrite failed: unknown strategy"}


# ── Section 8: both drivers run the same steps after the phases ─────────────


async def test_finish_answer_runs_verify_probe_then_translate_once():
    from reasoner.application.pipeline import ReasonerPipeline

    called: list[str] = []

    async def _verify(_self, st):
        called.append("verify")

    async def _out(_self, st):
        called.append("translate_out")

    async def _probe(st, services):
        called.append("probe")

    pipeline = ReasonerPipeline(router=MagicMock(), verbose=False)
    state = PipelineState(problem="q")
    state.pivot_active = True
    state.language_sensitive = True
    with (
        patch.object(ReasonerPipeline, "_phase_post_synthesis_verify", _verify),
        patch.object(ReasonerPipeline, "_phase_cross_language_translate_out", _out),
        patch(
            "reasoner.application.flows.language_probe_phase.run_language_probe_phase", _probe
        ),
    ):
        await pipeline._finish_answer(state)
        await pipeline._finish_answer(state)  # the web driver can reach it twice

    assert called == ["verify", "probe", "translate_out"]


async def test_web_driver_fuses_compresses_runs_then_finishes(monkeypatch):
    import reasoner.api.execution.pipeline as mod

    order: list[str] = []

    async def _fusion(st):
        order.append("fusion")

    async def _run(strategy, st):
        order.append("phases")

    async def _finish(st):
        order.append("finish")

    monkeypatch.setattr(mod, "compress_candidates", lambda st, on: order.append("compress"))
    await mod._fuse_then_run(
        SimpleNamespace(_phase_fusion=_fusion), SimpleNamespace(run=_run), object(),
        PipelineState(problem="q"), _finish,
    )

    assert order == ["fusion", "compress", "phases", "finish"]


async def test_web_driver_does_not_finish_a_run_that_stopped():
    import reasoner.api.execution.pipeline as mod

    finished: list = []

    async def _run(strategy, st):
        st._run_fatal = True

    async def _finish(st):
        finished.append(st)

    state = PipelineState(problem="q")
    state.decomposition = {"causal_chain": []}
    await mod._fuse_then_run(SimpleNamespace(), SimpleNamespace(run=_run), object(), state, _finish)

    assert finished == []


async def test_an_untranslated_answer_after_the_cap_says_so():
    from reasoner.application.pipeline import ReasonerPipeline

    called: list[str] = []

    async def _out(_self, st):
        called.append("translate_out")

    pipeline = ReasonerPipeline(router=MagicMock(), verbose=False)
    state = PipelineState(problem="q")
    state.pivot_active = True
    state.output_language = "Greek"
    state._spend_cap_exceeded = True
    with patch.object(ReasonerPipeline, "_phase_cross_language_translate_out", _out):
        await pipeline._finish_answer(state)

    assert called == []
    assert state.phase_warnings == ["Answer not translated to Greek: spend cap reached"]


async def test_finish_answer_books_its_calls_under_its_own_phase_key():
    from reasoner.application.pipeline import ReasonerPipeline

    seen: list[str] = []

    async def _verify(_self, st):
        seen.append(st._current_phase_key)

    pipeline = ReasonerPipeline(router=MagicMock(), verbose=False)
    state = PipelineState(problem="q")
    state._current_phase_key = "Phase 5: Synthesis"
    with patch.object(ReasonerPipeline, "_phase_post_synthesis_verify", _verify):
        await pipeline._finish_answer(state)

    assert seen == ["Run: Finish Answer"]
    assert state._current_phase_key == "Phase 5: Synthesis"


async def test_cli_does_not_finish_a_run_that_stopped():
    from reasoner.application.pipeline import ReasonerPipeline

    finished: list = []

    async def _finish(_self, st):
        finished.append(st)

    async def _noop(*a, **k):
        pass

    class _Runner:
        def __init__(self, *a, **k):
            self.services = None

        async def run(self, strategy, st):
            st._run_fatal = True

    with (
        patch.object(ReasonerPipeline, "_phase_pivot_in", _noop),
        patch.object(ReasonerPipeline, "_phase_fusion", _noop),
        patch.object(ReasonerPipeline, "_finish_answer", _finish),
        patch("reasoner.application.flows.runner.WorkflowRunner", _Runner),
    ):
        await ReasonerPipeline(router=MagicMock(), verbose=False).run(
            "q", method="multi_perspective"
        )

    assert finished == []


def test_web_driver_hook_is_finish_answer():
    import reasoner.api.execution.pipeline as mod

    pipeline = MagicMock()
    runner = mod._build_runner(
        pipeline, SimpleNamespace(preset="p"), "r1", MagicMock(), MagicMock()
    )

    assert runner.observer.before_synthesis_frame is pipeline._finish_answer


def test_a_compression_failure_is_recorded(monkeypatch):
    import reasoner.neuro.compression as compression
    from reasoner.application.services.run_steps import compress_candidates

    def _boom(*a, **k):
        raise ValueError("bad candidate")

    monkeypatch.setattr(compression, "smart_compress", _boom)
    state = PipelineState(problem="q")
    state.candidates = [{"content": "text"}]

    compress_candidates(state, True)

    assert state.candidates == [{"content": "text"}]
    assert state.degradations
