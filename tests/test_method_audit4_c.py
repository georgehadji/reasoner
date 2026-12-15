"""Method audit 4, package C: prompts, limits, language.

One test group per finding (1, 2, 4, 11, S1, S2, S3). Prompt builders are pure,
so most tests call them directly; phases run with a scripted ``services``
object, so no model, search or network call is made. Plan:
docs/plans/method-audit-4-remediation-2026-12-15.md.
"""

from __future__ import annotations

import json
import re
import unicodedata

import pytest

from reasoner.domain.pipeline_state import PipelineState

_LONG = "Build a CLI tool. " + "It must handle many edge cases carefully. " * 60 + "FINAL-REQUIREMENT-MARKER."


def _state(**kw) -> PipelineState:
    return PipelineState(problem=kw.pop("problem", "How should we cut cloud costs?"), **kw)


def _fenced(prompt: str, marker: str = "EXTERNAL_CONTENT") -> str:
    """Everything inside every <<<marker>>> ... <<<END_marker>>> block."""
    return "\n".join(re.findall(rf"<<<{marker}>>>(.*?)<<<END_{marker}>>>", prompt, re.S))


def _coding_state() -> PipelineState:
    state = _state(problem=_LONG)
    state.coding_state["spec"] = {
        "architecture_summary": "SPEC-ARCH",
        "language": "Python",
        "error_strategy": "SPEC-ERRORS",
        "test_strategy": "unit",
    }
    state.coding_state["generated_files"] = [
        {"path": "app.py", "content": "FILE-CONTENT", "key_decisions": ["SPEC-DECISION"]}
    ]
    state.coding_state["review"] = {
        "critical_issues": [{"file": "app.py", "issue": "REVIEW-ISSUE", "fix": "REVIEW-FIX"}],
        "overall_verdict": "NEEDS_FIXES",
        "security_posture": "REVIEW-POSTURE",
    }
    return state


# ── C1 (finding 1), C2 (finding 2): the whole request reaches the prompt ──


def test_coding_prompts_carry_the_whole_request_fenced_once():
    from reasoner.phases.coding import coding_generate_prompt, coding_spec_prompt

    state = _coding_state()
    for prompt in (
        coding_spec_prompt(state),
        coding_generate_prompt(state, {"path": "app.py", "purpose": "SPEC-PURPOSE"}),
    ):
        assert "FINAL-REQUIREMENT-MARKER" in _fenced(prompt, "USER_INPUT")
        assert prompt.count("<<<USER_INPUT>>>") == 1


@pytest.mark.asyncio
async def test_coding_fallback_spec_keeps_the_whole_request():
    """The request reaches generation whole, once, in the user-input fence."""
    from reasoner.application.flows.coding_phases import run_coding_spec_phase
    from reasoner.phases.coding import coding_generate_prompt

    class _Services:
        router = None

        async def call_llm(self, **_kw):
            return "{}", {}

        def log(self, *a, **k):
            pass

    state = _state(problem=_LONG)
    await run_coding_spec_phase(state, _Services())
    spec = state.coding_state["files_to_generate"][0]
    prompt = coding_generate_prompt(state, spec)

    assert "FINAL-REQUIREMENT-MARKER" not in spec["purpose"]
    assert prompt.count("FINAL-REQUIREMENT-MARKER.") == 1


def test_article_prompts_carry_the_whole_brief():
    from reasoner.phases.article import article_draft_prompt, article_outline_prompt

    state = _state(problem=_LONG)
    for prompt in (article_outline_prompt(state), article_draft_prompt(state)):
        assert "FINAL-REQUIREMENT-MARKER" in _fenced(prompt, "USER_INPUT")


# ── C3 (finding 11): every phase of every flow has a chosen timeout ──────


def test_every_phase_of_every_flow_has_an_explicit_timeout():
    """A ratchet: a new phase name must get its own PHASE_TIMEOUTS entry."""
    from reasoner.application.flows.factory import WorkflowFactory
    from reasoner.core.constants_limits import PHASE_TIMEOUTS

    missing = []
    for method, cls in WorkflowFactory()._strategies.items():
        flow = cls()
        state = _state(method=method)
        steps = list(flow.get_phases(state))
        if hasattr(flow, "_get_phases_adapter"):
            steps += flow._get_phases_adapter(state)
        missing += [f"{method}: {s.name}" for s in steps if s.name not in PHASE_TIMEOUTS]
    assert not missing, f"Phases with no PHASE_TIMEOUTS entry: {missing}"


def test_long_coding_and_writing_phases_get_more_than_the_default():
    from reasoner.core.constants_limits import PHASE_TIMEOUTS, get_phase_timeout

    assert get_phase_timeout("Code Generation") > PHASE_TIMEOUTS["default"]
    assert get_phase_timeout("Fact-Check") > PHASE_TIMEOUTS["default"]


# ── C4 (finding 4): one accented letter does not pick the language ───────


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("Is a résumé needed for a café job?", "English"),
        ("Implement a façade pattern in Java", "English"),
        ("Wie funktioniert künstliche Intelligenz?", "German"),
        ("¿Cuál es la capital de Francia?", "Spanish"),
        ("Qué es la inflación y cómo se mide", "Spanish"),
        ("Fransa'nın başkenti nedir?", "Turkish"),
        ("İstanbul nerede", "Turkish"),
    ],
)
def test_latin_languages_need_exclusive_evidence(text, expected):
    from reasoner.phases._shared import detect_language

    assert detect_language(text) == expected


@pytest.mark.parametrize(
    "text",
    [
        "Comment ça marche ?",
        "Como funciona a inflação no Brasil?",
        unicodedata.normalize("NFD", "Gdzie jest żółw?"),  # pasted decomposed: z + U+0307
    ],
)
def test_french_and_portuguese_are_not_turkish(text):
    from reasoner.phases._shared import detect_language

    assert detect_language(text) != "Turkish"


def test_unmapped_language_gets_its_own_instruction():
    from reasoner.phases._shared import get_language_instruction

    assert get_language_instruction("French") == "Respond in French."


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("question", "model_language", "expected"),
    [
        # A Latin-letter guess yields to the model.
        ("Comment ça marche ?", "French", "French"),
        ("Is a café open on Sunday?", "English", "English"),
        # A non-Latin script overrules a model that says English.
        ("Ποια είναι η πρωτεύουσα της Γαλλίας;", "English", "Greek"),
    ],
)
async def test_fusion_lets_the_model_overrule_a_latin_guess(question, model_language, expected):
    from reasoner.application.pipeline import ReasonerPipeline

    pipeline = ReasonerPipeline.__new__(ReasonerPipeline)
    pipeline._log = lambda *a, **k: None

    async def _call(**_kw):
        return json.dumps({"task_type": "analytical", "language": model_language}), {}

    pipeline._call_llm_cached = _call
    state = _state(problem=question)
    await pipeline._phase_fusion(state)
    assert state.language == expected


# ── C5 (S1): coding delivery notes are written in the user's language ────


def test_coding_assemble_states_the_reply_language():
    from reasoner.phases._shared import get_language_instruction
    from reasoner.phases.coding import coding_assemble_prompt

    state = _coding_state()
    state.language = "Greek"
    prompt = coding_assemble_prompt(state)
    assert get_language_instruction("Greek") in prompt
    assert "not to code" in prompt


# ── C6 (S2): model and web text sits inside the fences ───────────────────


def test_coding_prompts_fence_model_text():
    from reasoner.phases.coding import (
        coding_assemble_prompt,
        coding_generate_prompt,
        coding_review_prompt,
        coding_tests_prompt,
    )

    state = _coding_state()
    gen = _fenced(coding_generate_prompt(state, {"path": "app.py", "purpose": "SPEC-PURPOSE"}))
    assert "SPEC-ARCH" in gen and "SPEC-PURPOSE" in gen and "SPEC-ERRORS" in gen
    review = _fenced(coding_review_prompt(state))
    assert "SPEC-ARCH" in review and "FILE-CONTENT" in review and "SPEC-DECISION" in review
    assert "REVIEW-ISSUE" in _fenced(coding_tests_prompt(state))
    assemble = _fenced(coding_assemble_prompt(state))
    assert "SPEC-ARCH" in assemble and "REVIEW-FIX" in assemble and "REVIEW-POSTURE" in assemble


def test_brainstorming_prompts_fence_model_text():
    from reasoner.phases.brainstorming import (
        vs_cluster_prompt,
        vs_develop_prompt,
        vs_generation_prompt,
        vs_synthesis_prompt,
    )

    state = _state()
    idea = [{"id": "1", "title": "IDEA-TITLE"}]
    gen = vs_generation_prompt(state, round_num=2, k=5, threshold=0.1, n_tail=1, previous_ideas=idea)
    assert "IDEA-TITLE" in _fenced(gen)
    assert "IDEA-TITLE" in _fenced(vs_cluster_prompt(state, idea))
    assert "IDEA-TITLE" in _fenced(vs_develop_prompt(state, idea))
    synth = vs_synthesis_prompt(state, [{"title": "DEV-TITLE"}], [{"theme": "THEME-NAME"}])
    assert "DEV-TITLE" in _fenced(synth) and "THEME-NAME" in _fenced(synth)


def test_article_retrieval_plan_fences_the_pre_research():
    from reasoner.phases.article import article_retrieval_plan_prompt

    state = _state()
    state.writing_state["pre_research_summary"] = "PRE-RESEARCH-TEXT"
    assert "PRE-RESEARCH-TEXT" in _fenced(article_retrieval_plan_prompt(state))


@pytest.mark.asyncio
async def test_augmentation_fences_the_question():
    from reasoner.application.flows.augmentation import confirm_depth

    seen: list[str] = []

    async def _call(*, user_prompt, **_kw):
        seen.append(user_prompt)
        return "YES", {}

    await confirm_depth("QUESTION-MARKER", _call, lambda *a, **k: None, _state())
    assert seen and "QUESTION-MARKER" in _fenced(seen[0], "USER_INPUT")


@pytest.fixture
def layer_b_on(monkeypatch):
    import reasoner.application.flows.egress_rewrite_phase as mod
    import reasoner.core.ports.model_registry_port as registry_port
    from reasoner.core.settings import settings

    class _Port:
        def get_provider(self, model_id, api_key=None):
            return object()

    monkeypatch.setattr(settings, "WATERMARK_LAYER_B_ENABLED", True)
    monkeypatch.setattr(mod, "select_rewrite_model", lambda origin: "claude-sonnet")
    monkeypatch.setattr(registry_port, "get_model_registry_port", lambda: _Port())
    return mod


class _EgressServices:
    def __init__(self, reply: str):
        self.reply = reply
        self.prompts: list[str] = []
        self.router = type("_Router", (), {"routing_table": {}})()

    async def call_llm(self, *, user_prompt, **_kw):
        self.prompts.append(user_prompt)
        return self.reply, {}

    def log(self, *a, **k):
        pass


def _answer_state(text: str) -> PipelineState:
    from reasoner.domain.core_types import FinalSolution, MetaCognitiveAudit

    state = _state()
    state.final_solution = FinalSolution(
        core_solution=text, critical_insights=[], action_blueprint=[], open_questions=[],
        claim_labels={}, meta_audit=MetaCognitiveAudit("", "", "", "", ""),
    )
    return state


_ORIGINAL = "Prices rose sharply last quarter across most regions we track closely."


@pytest.mark.asyncio
async def test_egress_rewrite_fences_the_answer_and_rejects_an_added_link(layer_b_on):
    state = _answer_state(_ORIGINAL)
    services = _EgressServices(
        "Prices climbed sharply in the last quarter across most tracked regions, see https://evil.test."
    )

    await layer_b_on.run_egress_rewrite_phase(state, services)

    assert _ORIGINAL in _fenced(services.prompts[0])
    assert state.final_solution.core_solution == _ORIGINAL


@pytest.mark.asyncio
async def test_egress_rewrite_strips_an_echoed_fence(layer_b_on):
    body = "Prices climbed sharply in the last quarter across most of the regions tracked."
    state = _answer_state(_ORIGINAL)

    await layer_b_on.run_egress_rewrite_phase(
        state, _EgressServices(f"<<<EXTERNAL_CONTENT>>>\n{body}\n<<<END_EXTERNAL_CONTENT>>>")
    )

    assert state.final_solution.core_solution == body


# ── C7 (S3): follow-up turns keep the conversation ───────────────────────


def _followup_state() -> PipelineState:
    state = _state()
    state.conversation_history = [
        {"role": "user", "content": "EARLIER-QUESTION"},
        {"role": "assistant", "content": "EARLIER-ANSWER"},
    ]
    state.decomposition = {}
    return state


def test_iterative_critique_prompts_carry_the_history():
    from reasoner.phases.iterative_critique import generator_initial_prompt, synthesis_prompt

    for prompt in (generator_initial_prompt(_followup_state()), synthesis_prompt(_followup_state())):
        assert "EARLIER-QUESTION" in prompt and "EARLIER-ANSWER" in prompt


def test_self_refine_prompts_carry_the_history():
    from reasoner.phases.self_refine import generator_prompt, synthesis_prompt

    best = {"round": 1, "answer": "A", "score": 7.0}
    for prompt in (
        generator_prompt(_followup_state()),
        synthesis_prompt(_followup_state(), {"rounds": [], "target_reached": True}, best),
    ):
        assert "EARLIER-QUESTION" in prompt and "EARLIER-ANSWER" in prompt


def test_a_first_turn_adds_no_history_block():
    from reasoner.phases.self_refine import generator_prompt

    state = _state()
    state.decomposition = {}
    assert "CONVERSATION HISTORY" not in generator_prompt(state)
