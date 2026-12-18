"""Regression tests: Phase 2 perspectives must actually reach PipelineState.

run_perspectives_phase() built a PhaseOutput delta and returned it, but every
executor calls the phase function and discards the return:

  - api/execution/pipeline.py:301  `await fn(state, _services)`   (SSE path)
  - application/flows/runner.py:168 `await asyncio.wait_for(fn(...))`
  - application/flows/services.py:99 `await step.fn(state, self)`

Only the DAG runner in flows/pipeline_flow.py ever called apply_to(), and it had
no production caller. So on the SSE path — the one real /api/run traffic takes —
state.candidates stayed empty even though Phase 2 had spent tokens on every
perspective. Phase 3 then hit its `if not state.candidates: return` guard and
skipped silently with 0 tokens, and the UI rendered "No content for this phase".

Every sibling phase (run_critique_phase, run_stress_test_phase) mutates state
directly; Phase 2 was the odd one out.

Both the DAG runner and PhaseOutput itself have since been deleted as dead code
(see docs/adr/006-mutable-pipeline-state.md). The phase now accumulates into
plain locals and extends state.candidates/state.errors once, after the loop.
These tests assert *outcomes*, never the mechanism, which is exactly why they
survived that refactor unchanged — keep them that way.
"""

import json
from types import SimpleNamespace

import pytest

from reasoner.domain.pipeline_state import PipelineState


class _FakeRouter:
    """Cross-bloc routing so the diversity warning path stays quiet."""

    def __init__(self):
        self.primary = SimpleNamespace(model="anthropic/claude-sonnet")
        self.routing_table = {
            "constructive": SimpleNamespace(model="anthropic/claude-sonnet"),
            "destructive": SimpleNamespace(model="deepseek/deepseek-v3.2"),
            "systemic": SimpleNamespace(model="mistralai/mistral-small"),
            "minimalist": SimpleNamespace(model="openai/gpt-4o"),
        }


class _FakeServices:
    def __init__(self, fail_roles: set[str] | None = None, served: dict[str, str] | None = None):
        self.router = _FakeRouter()
        self.fail_roles = fail_roles or set()
        # role -> model that actually served it (what call_llm reports in metadata)
        self.served = served or {}
        self.roles_called: list[str] = []

    def log(self, *args, **kwargs) -> None:
        pass

    async def call_llm(self, role: str, **kwargs):
        self.roles_called.append(role)
        if role in self.fail_roles:
            raise RuntimeError(f"{role} provider exploded")
        payload = {
            "core_analysis": f"Analysis from {role}.",
            "key_insights": [f"{role} insight"],
        }
        model = self.served.get(role, f"fake/{role}")
        meta = {"model": model, "input_tokens": 10, "output_tokens": 20}
        return json.dumps(payload), meta


def _state() -> PipelineState:
    state = PipelineState(problem="Should we migrate to Postgres?")
    state.language = "English"
    return state


@pytest.mark.asyncio
async def test_perspectives_populate_state_candidates():
    """The whole point of Phase 2: its candidates must land on the state."""
    from reasoner.application.flows.perspective_phases import run_perspectives_phase

    state = _state()
    services = _FakeServices()

    await run_perspectives_phase(state, services)

    assert state.candidates, "Phase 2 produced candidates but none reached PipelineState"
    assert len(state.candidates) == len(services.roles_called)


@pytest.mark.asyncio
async def test_critique_runs_after_perspectives():
    """Phase 3 must not skip after a successful Phase 2.

    This is the user-visible bug: critique hit `if not state.candidates: return`
    and reported "No content for this phase" with 0 tokens.
    """
    from reasoner.application.flows.perspective_phases import (
        run_critique_phase,
        run_perspectives_phase,
    )

    state = _state()
    services = _FakeServices()

    await run_perspectives_phase(state, services)
    before = len(services.roles_called)
    await run_critique_phase(state, services)

    assert "scoring" in services.roles_called, "critique skipped — it saw no candidates"
    assert len(services.roles_called) > before


@pytest.mark.asyncio
async def test_failed_perspective_is_recorded_on_state_errors():
    """A perspective that raises must surface as a state error, not vanish."""
    from reasoner.application.flows.perspective_phases import run_perspectives_phase

    state = _state()
    services = _FakeServices(fail_roles={"destructive"})

    await run_perspectives_phase(state, services)

    assert any("destructive" in e for e in state.errors)
    # The surviving perspectives still count.
    assert state.candidates


@pytest.mark.asyncio
async def test_all_perspectives_failing_raises_phase_error():
    """Zero candidates is an execution failure: the runner counts an exhausted
    quality gate as a completion, so only a raise stops the run before synthesis."""
    from reasoner.application.flows.perspective_phases import run_perspectives_phase
    from reasoner.core.exceptions import PhaseError

    state = _state()
    services = _FakeServices(
        fail_roles={"constructive", "destructive", "systemic", "minimalist"}
    )

    with pytest.raises(PhaseError) as exc:
        await run_perspectives_phase(state, services)

    assert exc.value.phase == 2
    assert len(state.errors) == 4
    assert not state.candidates


@pytest.mark.asyncio
async def test_single_surviving_perspective_warns_but_continues():
    from reasoner.application.flows.perspective_phases import run_perspectives_phase

    state = _state()
    services = _FakeServices(fail_roles={"destructive", "systemic", "minimalist"})

    await run_perspectives_phase(state, services)

    assert len(state.candidates) == 1
    assert any(
        e.get("type") == "phase_warning" and "one perspective" in e["message"].lower()
        for e in state.pending_events
    )


@pytest.mark.asyncio
async def test_model_used_records_the_serving_model():
    from reasoner.application.flows.perspective_phases import run_perspectives_phase

    state = _state()
    services = _FakeServices(served={"constructive": "anthropic/claude-sonnet"})

    await run_perspectives_phase(state, services)

    by_persp = {c.perspective.value: c.model_used for c in state.candidates}
    assert by_persp["constructive"] == "anthropic/claude-sonnet"
    assert all(by_persp.values())


def _warnings(state) -> list[str]:
    return [e["message"] for e in state.pending_events if e.get("type") == "phase_warning"]


@pytest.mark.asyncio
async def test_fallback_collapse_is_warned_after_the_run():
    """Routing was diverse, but two survivors were both served by one fallback model."""
    from reasoner.application.flows.perspective_phases import run_perspectives_phase

    state = _state()
    services = _FakeServices(
        fail_roles={"systemic", "minimalist"},
        served={"constructive": "openai/gpt-4o", "destructive": "openai/gpt-4o"},
    )

    await run_perspectives_phase(state, services)

    assert any("same model" in w for w in _warnings(state))


@pytest.mark.asyncio
async def test_all_us_routing_still_warns_about_a_single_bloc():
    from reasoner.application.flows.perspective_phases import run_perspectives_phase

    state = _state()
    services = _FakeServices()
    for role in ("constructive", "destructive", "systemic", "minimalist"):
        services.router.routing_table[role] = SimpleNamespace(model=f"openai/model-{role}")

    await run_perspectives_phase(state, services)

    assert any("single geopolitical bloc" in w for w in _warnings(state))


def test_no_local_vendor_bloc_table_in_flows():
    """The bloc table lives in the registry; flows reach it through the port."""
    import pathlib

    flows = pathlib.Path(__file__).resolve().parent.parent / "src/reasoner/application/flows"
    offenders = [p.name for p in flows.glob("*.py") if "_CN = {" in p.read_text(encoding="utf-8")]
    assert not offenders, f"duplicate vendor→bloc table in: {offenders}"


class _ShapedServices(_FakeServices):
    """Per-role payloads or exceptions, for the fan-out failure tests."""

    def __init__(self, payload_for=None, raise_for=None):
        super().__init__()
        self.payload_for = payload_for or {}
        self.raise_for = raise_for or {}

    async def call_llm(self, role: str, **kwargs):
        self.roles_called.append(role)
        if role in self.raise_for:
            raise self.raise_for[role]
        payload = self.payload_for.get(role) or {
            "core_analysis": f"Analysis from {role}.", "key_insights": [f"{role} insight"],
        }
        return json.dumps(payload), {"model": f"fake/{role}"}


@pytest.mark.asyncio
async def test_a_non_text_insight_does_not_cost_the_siblings():
    """Application audit F1: the hallucination filter joined key_insights as text
    outside any try, so one object in the list failed the whole parallel fan-out."""
    from reasoner.application.flows.perspective_phases import run_perspectives_phase

    state = _state()
    services = _ShapedServices(payload_for={
        "constructive": {"core_analysis": "x", "key_insights": [{"insight": "y"}, 3]},
    })

    await run_perspectives_phase(state, services, parallel=True)

    assert len(state.candidates) == len(services.roles_called)
    assert all(isinstance(i, str) for c in state.candidates for i in c.key_insights)


@pytest.mark.asyncio
@pytest.mark.parametrize("parallel", [True, False])
async def test_a_run_fatal_perspective_failure_stops_the_run(parallel):
    """Application audit F3: exhausted credits on one perspective were logged and
    the run kept billing; every other fan-out re-raises a run-fatal cause."""
    from reasoner.application.flows.perspective_phases import run_perspectives_phase
    from reasoner.core.exceptions import ProviderCreditsExhaustedError

    services = _ShapedServices(raise_for={"constructive": ProviderCreditsExhaustedError("402")})

    with pytest.raises(ProviderCreditsExhaustedError):
        await run_perspectives_phase(_state(), services, parallel=parallel)


@pytest.mark.asyncio
async def test_sequential_perspectives_stop_calling_after_a_run_fatal_failure():
    """PR 379 review: the sequential loop kept billing the remaining perspectives."""
    from reasoner.application.flows.perspective_phases import run_perspectives_phase
    from reasoner.core.exceptions import ProviderCreditsExhaustedError

    services = _ShapedServices(raise_for={"constructive": ProviderCreditsExhaustedError("402")})

    with pytest.raises(ProviderCreditsExhaustedError):
        await run_perspectives_phase(_state(), services, parallel=False)

    assert services.roles_called == ["constructive"]
