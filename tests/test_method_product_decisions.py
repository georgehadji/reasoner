"""Removed methods (docs/plans/method-product-decisions-2026-12-11.md, items 1-3).

cross_language and subagent ran plain multi-perspective, and image_gen presets
made no image on the reasoning endpoint. A new request naming one is refused
with the reason; a saved run that names one still loads and resumes as
multi-perspective, the flow it ran.
"""

from __future__ import annotations

import os

os.environ.setdefault("CSRF_ENFORCE_BACKEND", "false")

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import ValidationError

from reasoner.api.schemas import FollowupRequest, RunRequest
from reasoner.application.flows.factory import WorkflowFactory
from reasoner.application.flows.multi_perspective import MultiPerspectiveFlow
from reasoner.application.services.pipeline_service import PipelineSerializationService
from reasoner.core.aggregates.pipeline import PipelineAggregate
from reasoner.domain.pipeline_state import PipelineState
from reasoner.domain.preset_core import retired_to_multi_perspective
from reasoner.domain.preset_registry import PRESETS
from reasoner.presets import get_method_from_preset

REMOVED = [
    "cross-language-budget",
    "cross-language-premium",
    "cross-language-western-budget",
    "subagent-budget",
    "subagent-western-premium",
]
IMAGE = ["image-gen-budget", "image-gen-premium", "image-gen-western-premium"]


def _error(preset: str, model=RunRequest) -> str:
    kwargs = {"question": "q", "conversation_id": "c", "history": [], "previous_synthesis": ""}
    with pytest.raises(ValidationError) as exc:
        if model is RunRequest:
            RunRequest(problem="What should we do?", preset=preset)
        else:
            FollowupRequest(preset=preset, **kwargs)
    return str(exc.value)


@pytest.mark.parametrize("preset", REMOVED + IMAGE)
def test_removed_presets_are_not_registered(preset):
    assert preset not in PRESETS


@pytest.mark.parametrize("model", [RunRequest, FollowupRequest])
@pytest.mark.parametrize("preset", REMOVED)
def test_removed_preset_is_refused_with_the_reason(preset, model):
    msg = _error(preset, model)
    assert f"Invalid preset '{preset}': it was removed" in msg
    assert "multi-perspective preset" in msg


@pytest.mark.parametrize("preset", IMAGE)
def test_image_gen_preset_is_refused_by_the_reasoning_request(preset):
    msg = _error(preset)
    assert "not a reasoning preset" in msg
    assert "POST /api/generate-image" in msg


def test_refusal_is_a_422_with_the_message():
    app = FastAPI()

    @app.post("/run")
    async def run(req: RunRequest) -> dict:
        return {"preset": req.preset}

    resp = TestClient(app).post("/run", json={"problem": "Hi there", "preset": "image-gen-budget"})
    assert resp.status_code == 422
    assert "/api/generate-image" in resp.text


def test_live_presets_still_validate():
    assert RunRequest(problem="Hi there", preset="multi-perspective-budget").preset == (
        "multi-perspective-budget"
    )


@pytest.mark.parametrize("method", ["cross_language", "subagent", "image_gen"])
def test_factory_no_longer_registers_the_method_but_runs_it_as_multi_perspective(method):
    factory = WorkflowFactory()
    assert not factory.is_migrated(method)
    assert isinstance(factory.get_strategy(method), MultiPerspectiveFlow)


@pytest.mark.parametrize(
    "method,preset,resumes_on",
    [
        ("cross_language", "cross-language-premium", "multi-perspective-premium"),
        ("subagent", "subagent-western-budget", "multi-perspective-western-budget"),
        ("image_gen", "image-gen-budget", "multi-perspective-budget"),
    ],
)
def test_saved_run_on_a_removed_method_still_loads_and_resumes(method, preset, resumes_on):
    state = PipelineState(problem="Saved question", preset_name=preset, method=method)
    loaded = PipelineSerializationService._from_dict(PipelineSerializationService.to_dict(state))
    assert loaded.method == method
    assert loaded.preset_name == preset

    aggregate = PipelineAggregate("p1")
    aggregate._state_data.method = method
    aggregate._state_data.preset = preset
    restored = PipelineAggregate.from_dict(aggregate.to_dict())
    assert restored._state_data.method == method

    assert get_method_from_preset(preset) == "multi-perspective"
    assert retired_to_multi_perspective(preset) == resumes_on
    # resume-stream builds a RunRequest from the mapped preset.
    assert RunRequest(problem="Saved question", preset=resumes_on).preset == resumes_on


def test_live_preset_is_not_remapped():
    assert retired_to_multi_perspective("debate-premium") == "debate-premium"
