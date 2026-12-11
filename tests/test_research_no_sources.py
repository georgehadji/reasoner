"""Research synthesis says when there were no sources, and keys on the method.

With no search provider, or no results, the research phase returned quietly
and synthesis answered from model knowledge with no warning. Citation
discipline also applied only when the preset's name contained "research".
"""

from __future__ import annotations

from reasoner.domain.pipeline_state import PipelineState
from reasoner.phases._universal import synthesis_prompt


def _state(**kw) -> PipelineState:
    return PipelineState(problem="What changed in the 2026 EU AI Act guidance?", **kw)


def test_research_with_no_sources_is_told_to_say_so():
    prompt = synthesis_prompt(_state(preset_name="research-budget", method="research"))
    assert "NO WEB SOURCES" in prompt
    assert "RESEARCH METHOD CITATION" not in prompt


def test_research_method_with_another_preset_gets_citation_discipline():
    state = _state(preset_name="custom", method="research")
    state.web_discovery_results = [{"title": "Guidance", "url": "https://example.org/a"}]
    prompt = synthesis_prompt(state)
    assert "RESEARCH METHOD CITATION" in prompt
    assert "NO WEB SOURCES" not in prompt


def test_other_methods_get_neither_note():
    prompt = synthesis_prompt(_state(preset_name="debate-budget", method="debate"))
    assert "NO WEB SOURCES" not in prompt and "RESEARCH METHOD CITATION" not in prompt
