"""The web driver runs fusion before the phases, as ReasonerPipeline.run does.

Without it every web run reasoned with state.language "English" (so every
prompt said "Respond in English."), no task type, and empty Jury guidelines
and Delphi sub-problems.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from reasoner.api.execution import pipeline as execution
from reasoner.domain.pipeline_state import PipelineState


class _Pipeline:
    def __init__(self, fail: bool = False) -> None:
        self.fused = 0
        self.fail = fail
        self.steps: list[str] = []

    async def _phase_fusion(self, state: PipelineState) -> None:
        self.steps.append("fusion")
        self.fused += 1
        if self.fail:
            raise RuntimeError("provider down")
        state.language = "Greek"
        state.decomposition = {"causal_chain": [], "assumptions": [], "failure_modes": [],
                               "critical_sources": [], "jury_guidelines": ["cite sources"]}


def _runner(seen: list):
    async def run(strategy, state):
        seen.append((state.language, state.decomposition))
    return SimpleNamespace(run=run)


@pytest.mark.asyncio
async def test_fusion_runs_before_the_phases():
    pipeline, seen = _Pipeline(), []
    await execution._fuse_then_run(
        pipeline, _runner(seen), object(), PipelineState(problem="q")
    )
    assert pipeline.fused == 1
    assert seen[0][0] == "Greek"
    assert seen[0][1]["jury_guidelines"] == ["cite sources"]


@pytest.mark.asyncio
async def test_a_decomposed_state_is_not_fused_again():
    pipeline, seen = _Pipeline(), []
    state = PipelineState(problem="q")
    state.decomposition = {"causal_chain": [], "assumptions": [], "failure_modes": [],
                           "critical_sources": []}
    await execution._fuse_then_run(pipeline, _runner(seen), object(), state)
    assert pipeline.fused == 0 and len(seen) == 1


@pytest.mark.asyncio
async def test_a_failed_fusion_still_runs_the_phases():
    pipeline, seen = _Pipeline(fail=True), []
    await execution._fuse_then_run(
        pipeline, _runner(seen), object(), PipelineState(problem="q")
    )
    assert pipeline.fused == 1 and len(seen) == 1


@pytest.mark.asyncio
async def test_the_blocked_frame_says_why():
    from unittest.mock import AsyncMock

    from reasoner.api.execution.sse_observer import RunStream

    stream = RunStream.__new__(RunStream)
    stream.persist = AsyncMock()
    stream.both = AsyncMock()
    await stream.blocked("Input blocked: potential prompt injection detected", None)
    error, done = (call.args[0] for call in stream.both.await_args_list)
    assert error["error_code"] == "INVALID_INPUT"
    assert error["message"].startswith("Input blocked")
    assert done == {"type": "done", "errors": [error["message"]]}
