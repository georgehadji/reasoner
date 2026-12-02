"""Synthesis prompt rendering of deep-read source structures.

The deep-read phase that used to fill these fields had no caller and was
deleted (audit 8 WS12-2); vetted_context entries can still carry them.
"""

from reasoner.models import PipelineState
from reasoner.phases import synthesis_prompt


def test_synthesis_prompt_includes_deep_read_structures():
    state = PipelineState(problem="When will AGI arrive?")
    state.vetted_context = [
        {
            "url": "https://example.com/survey",
            "title": "Expert Survey",
            "summary": "Median estimate 2040.",
            "key_facts": ["2040 median", "2075 90th percentile"],
            "relevant_quotes": ["'Experts disagree'"],
            "vetting_flags": [],
        }
    ]
    prompt = synthesis_prompt(state)
    assert "with extracted summaries" in prompt
    assert "Median estimate 2040." in prompt
    assert "2040 median" in prompt
    assert "'Experts disagree'" in prompt


def test_synthesis_prompt_falls_back_to_discovery_results():
    state = PipelineState(problem="When will AGI arrive?")
    state.vetted_context = []
    state.web_discovery_results = [
        {"url": "https://fallback.com", "title": "Fallback Article"}
    ]
    prompt = synthesis_prompt(state)
    assert "Fallback Article" in prompt
    assert "with extracted summaries" not in prompt
