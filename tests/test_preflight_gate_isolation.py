"""Regression tests: neuro recall must never starve HyperGate routing.

Preflight used to run neuro recall and HyperGate *sequentially inside one
shared timeout*. Recall goes first and is an HTTP self-call, so whenever it
stalled the gate never ran, gate_decision_fb stayed None, and preflight fell
back to action="pipeline" — the most expensive path. A 5-character "hello"
would fan out to a full multi-model pipeline.

Recall is enrichment; the gate decides whether to spend money at all. These
tests pin that a slow/failing recall cannot change the routing decision.
"""

import asyncio
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest


def _orchestrator():
    from reasoner.application.orchestrator import PipelineOrchestrator
    from reasoner.application.services.pipeline_service import PipelineService
    from reasoner.application.services.preset_service import PresetService

    return PipelineOrchestrator(PresetService(), PipelineService())


def _command(problem: str = "hello"):
    """preflight() reads its input via getattr, so a namespace is enough here
    and keeps these tests decoupled from the Command dataclass signature."""
    return SimpleNamespace(
        problem=problem,
        preset="multi-perspective-budget",
        top_k=2,
        routing=None,
        no_cache=False,
        force_pipeline=False,
    )


class _FakeGate:
    """Stands in for HyperGateAgent — returns `direct` with no LLM call."""

    def __init__(self, *args, **kwargs):
        pass

    async def decide(self, problem: str):
        from reasoner.hypergate.gate_agent import GateDecision

        return GateDecision(
            action="direct",
            confidence=1.0,
            reasoning="Very short prompt, assumed direct",
            complexity="simple",
        )


@pytest.fixture
def _no_providers():
    """Keep preflight from building real LLM providers."""
    mock_provider = MagicMock()
    with patch(
        "reasoner.infrastructure.llm.registry.build_provider", return_value=mock_provider
    ), patch(
        "reasoner.infrastructure.llm.router.build_provider", return_value=mock_provider
    ):
        yield


@pytest.fixture
def _dev_env():
    from reasoner.core.settings import settings

    original = settings.ENVIRONMENT
    settings.ENVIRONMENT = "development"
    yield
    settings.ENVIRONMENT = original


@pytest.mark.asyncio
async def test_slow_neuro_recall_does_not_starve_gate(_no_providers, _dev_env):
    """A recall that outlives its budget must not downgrade routing to pipeline.

    The gate answers `direct` instantly. Before the fix, recall's stall consumed
    the shared budget and preflight fell back to "pipeline".
    """
    orch = _orchestrator()

    async def _slow_recall(*args, **kwargs):
        await asyncio.sleep(30)
        return []

    with patch.object(
        type(orch), "_recall_neuro_context", new=_slow_recall
    ), patch("reasoner.application.orchestrator.HyperGateAgent", _FakeGate):
        decision = await orch.preflight(_command("hello"))

    assert decision.action == "direct"
    assert decision.recalled_chunks == []


@pytest.mark.asyncio
async def test_failing_neuro_recall_does_not_starve_gate(_no_providers, _dev_env):
    """A recall that raises must not affect routing either."""
    orch = _orchestrator()

    async def _boom_recall(*args, **kwargs):
        raise RuntimeError("neuro down")

    with patch.object(
        type(orch), "_recall_neuro_context", new=_boom_recall
    ), patch("reasoner.application.orchestrator.HyperGateAgent", _FakeGate):
        decision = await orch.preflight(_command("hello"))

    assert decision.action == "direct"
    assert decision.recalled_chunks == []


@pytest.mark.asyncio
async def test_fast_recall_still_populates_chunks(_no_providers, _dev_env):
    """The happy path must keep working: recalled context reaches the decision."""
    orch = _orchestrator()
    chunks = [{"text": "remembered context"}]

    async def _fast_recall(*args, **kwargs):
        return chunks

    with patch.object(
        type(orch), "_recall_neuro_context", new=_fast_recall
    ), patch("reasoner.application.orchestrator.HyperGateAgent", _FakeGate):
        decision = await orch.preflight(_command("hello"))

    assert decision.action == "direct"
    assert decision.recalled_chunks == chunks


@pytest.mark.asyncio
async def test_gate_timeout_still_falls_back_to_pipeline(_no_providers, _dev_env):
    """Preserve existing semantics: if the *gate* stalls, we still run the pipeline."""
    orch = _orchestrator()

    class _StalledGate:
        def __init__(self, *args, **kwargs):
            pass

        async def decide(self, problem: str):
            await asyncio.sleep(30)

    async def _fast_recall(*args, **kwargs):
        return []

    with patch.object(
        type(orch), "_recall_neuro_context", new=_fast_recall
    ), patch("reasoner.application.orchestrator.HyperGateAgent", _StalledGate):
        decision = await orch.preflight(_command("hello"))

    assert decision.action == "pipeline"


# The two cases below replace tests/test_api_gate.py, skipped since its patch
# targets (reasoner.llm, reasoner.pipeline) stopped existing (audit 8 WS7-12).


@pytest.mark.asyncio
async def test_gate_error_falls_back_to_pipeline(_no_providers, _dev_env):
    orch = _orchestrator()

    class _BrokenGate:
        def __init__(self, *args, **kwargs):
            pass

        async def decide(self, problem: str):
            raise RuntimeError("unexpected")

    async def _fast_recall(*args, **kwargs):
        return []

    with patch.object(
        type(orch), "_recall_neuro_context", new=_fast_recall
    ), patch("reasoner.application.orchestrator.HyperGateAgent", _BrokenGate):
        decision = await orch.preflight(_command("hello"))

    assert decision.action == "pipeline"


@pytest.mark.asyncio
async def test_force_pipeline_never_builds_the_gate(_no_providers, _dev_env):
    orch = _orchestrator()
    command = _command("hello")
    command.force_pipeline = True

    async def _fast_recall(*args, **kwargs):
        return []

    with patch.object(
        type(orch), "_recall_neuro_context", new=_fast_recall
    ), patch("reasoner.application.orchestrator.HyperGateAgent") as gate_cls:
        decision = await orch.preflight(command)

    gate_cls.assert_not_called()
    assert decision.action == "pipeline"


async def _preflight(action: str = "direct", state=None, **fields):
    from reasoner.hypergate.gate_agent import GateDecision

    class _Gate(_FakeGate):
        async def decide(self, problem: str):
            return GateDecision(action=action, confidence=1.0, reasoning="r")

    async def _no_recall(*args, **kwargs):
        return []

    orch = _orchestrator()
    command = _command("Define a pricing strategy")
    vars(command).update(fields)
    with patch.object(type(orch), "_recall_neuro_context", new=_no_recall), patch(
        "reasoner.application.orchestrator.HyperGateAgent", _Gate
    ):
        return await orch.preflight(command, state)


@pytest.mark.asyncio
@pytest.mark.parametrize(("preset", "turn", "action"), [
    ("debate-premium", 1, "pipeline"),
    ("debate-premium", 2, "direct"),  # a follow-up only carries the preset
    ("multi-perspective-budget", 1, "direct"),  # the default: same as none given
    ("auto-budget", 1, "direct"),
])
async def test_a_named_preset_runs_its_pipeline(_no_providers, _dev_env, preset, turn, action):
    state = SimpleNamespace(turn_number=turn)
    assert (await _preflight(state=state, preset=preset)).action == action


@pytest.mark.asyncio
async def test_forced_web_search_is_never_answered_from_memory(_no_providers, _dev_env):
    assert (await _preflight(web_search=True)).action == "web_search"


@pytest.mark.asyncio
async def test_a_web_search_follow_up_keeps_the_conversation(_no_providers, _dev_env, monkeypatch):
    import reasoner.api.execution.pipeline as mod

    history = [{"role": "user", "content": "Tell me about Tesla"}]
    state = SimpleNamespace(
        turn_number=2, conversation_history=history, previous_synthesis="A car maker"
    )
    decision = await _preflight("web_search", state=state)
    seen: dict = {}

    async def _direct(*args, **kwargs):
        seen.update(kwargs)
        yield 'data: {"type": "done", "errors": []}\n\n'

    async def _emit(chunk):
        return None

    from reasoner.core.settings import settings

    monkeypatch.setattr(settings, "OPENROUTER_WEB_SEARCH_ENABLED", True)
    monkeypatch.setattr(mod, "_stream_direct_answer", _direct)
    await mod._answer_without_a_pipeline(
        decision, SimpleNamespace(problem="its price now?"), "r", None, SimpleNamespace(emit=_emit)
    )
    assert seen["web_search"] is True
    assert seen["conversation_history"] == history
    assert seen["previous_synthesis"] == "A car maker"
    assert seen["turn_number"] == 2
