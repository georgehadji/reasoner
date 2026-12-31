"""T6 defect-hunt: extract_json must not rewrite the *contents* of string values.

D1 (VERIFIED, fixed): ``_strip_trailing_commas`` ran ``re.sub(r',\\s*([}\\]])')``
over the whole response, including inside string literals, and did so *before*
the first strict parse attempt. Any model answer whose text contained a comma
followed by whitespace and a ``}``/``]`` — a code snippet, an embedded JSON
example, ordinary prose — came back silently altered. No exception, no log.

D2 (VERIFIED, NOT fixed — see docs/reports/defect-hunt-2026-09-01/T6-parsing-state.md):
bare ``NaN``/``Infinity`` survive the parse as non-finite floats, which
``safe_float`` then clamps to the *maximum* bound (10.0) instead of the default.
The single-chokepoint fix lives in ``reasoner.utils.json_safe.safe_json_loads``,
outside the T6 surface, so it is escalated rather than applied here.
"""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from reasoner.core.parsing import extract_json, safe_float


# ── D1 proof-of-defect (fails without the fix) ──────────────────────────────

@pytest.mark.parametrize(
    "value",
    [
        "items = [1, 2, ]",
        "Choose A, B, or C, } is the closing token.",
        'schema is {"x": 1, } — note the trailing comma',
        "a, ] b, } c",
    ],
    ids=["array-literal", "prose-brace", "embedded-json", "both-delimiters"],
)
def test_string_values_survive_trailing_comma_repair(value: str) -> None:
    """A comma inside a string value is data, not JSON syntax."""
    payload = json.dumps({"content": value})
    assert extract_json(payload)["content"] == value


# ── Boundary cases ──────────────────────────────────────────────────────────

def test_empty_and_blank_input_still_yield_empty_dict() -> None:
    assert extract_json("") == {}
    assert extract_json("   \n\t ") == {}


def test_string_that_is_only_a_delimiter_sequence() -> None:
    payload = json.dumps({"k": ", }"})
    assert extract_json(payload)["k"] == ", }"


def test_escaped_quote_inside_value_does_not_desynchronise_the_scanner() -> None:
    """An escaped quote must not be read as the end of the string literal."""
    value = 'he said \\"go, ]\\" then left'
    payload = '{"a": "he said \\"go, ]\\" then left", "b": [1, 2, ],}'
    result = extract_json(payload)
    assert result["a"] == value.replace("\\", "")
    assert result["b"] == [1, 2]


# ── D3 proof-of-defect: truncation repair must precede the array fallback ──

def test_truncated_object_keeps_its_keys_not_just_an_inner_array() -> None:
    """A token-limit cutoff mid-object used to return only the inner array.

    ``_repair_truncated_json`` sat *after* the array fallback, so a response cut
    mid-object whose inner array was complete matched the array branch first and
    came back as ``{"results": [...]}`` — every named key silently discarded.
    """
    result = extract_json(
        '{"core_solution": "long text", "critical_insights": ["x", "y"], '
        '"action_blueprint": ["do a"], "open_q'
    )
    assert result["core_solution"] == "long text"
    assert result["critical_insights"] == ["x", "y"]
    assert "results" not in result


def test_unterminated_final_string_still_repairs_structure() -> None:
    """Truncated output: the tail is treated as non-string, so repair still runs."""
    result = extract_json('{"a": 1, "b": [1, 2, ], "c": "cut off her')
    assert result["a"] == 1
    assert result["b"] == [1, 2]


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("[1, 2, 3]", {"results": [1, 2, 3]}),
        ("[]", {"results": []}),
        ('{"items": ["one", "two", "thr', {"items": ["one", "two"]}),
    ],
    ids=["root-array", "empty-array", "truncated-array"],
)
def test_array_roots_still_reach_the_array_fallback(raw: str, expected: dict) -> None:
    """No-regression: reordering must not steal genuinely array-rooted responses."""
    assert extract_json(raw) == expected


# ── No-regression: real trailing commas are still removed ───────────────────

@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ('{"a": 1, "b": [1, 2, ],}', {"a": 1, "b": [1, 2]}),
        ('{"a": 1,}', {"a": 1}),
        ('{\n  "a": [\n    1,\n    2,\n  ],\n}', {"a": [1, 2]}),
        ('```json\n{"a": 1, "b": 2,}\n```', {"a": 1, "b": 2}),
        ("Here you go:\n{'x': 1}\n{\"a\": 1,}", {"a": 1}),
    ],
    ids=["nested", "flat", "multiline", "fenced", "prose-preamble"],
)
def test_structural_trailing_commas_are_still_stripped(raw: str, expected: dict) -> None:
    assert extract_json(raw) == expected


# Backspace and form feed are left out: before a letter they are LaTeX whose
# backslash was not doubled ("\\beta", "\\frac"), and are read as that.
_TEXT = st.text(st.characters(exclude_characters="\b\f", exclude_categories=["Cs"]), max_size=200)


@settings(max_examples=200, deadline=None)
@given(st.dictionaries(_TEXT.filter(bool), _TEXT, max_size=6))
def test_any_valid_json_object_round_trips_unchanged(payload: dict[str, str]) -> None:
    """Property: extract_json is the identity on well-formed JSON objects."""
    assert extract_json(json.dumps(payload)) == payload


# ── D2: fixed. Was escalated (chokepoint sat outside the T6 file surface) ──
# The xfail(strict=True) that stood here is gone because it now passes: the
# fix landed in reasoner.utils.json_safe.safe_json_loads (parse_constant) and
# reasoner.core.parsing.safe_float.

def test_non_finite_json_constants_do_not_survive_the_parse() -> None:
    """The original proof-of-defect: this raised ValueError on allow_nan=False.

    Three parse routes had to be closed, not the one the escalation named:
    safe_json_loads' parse_constant, safe_float's clamp, and
    _extract_json_dict_fallback, which reconstructs dicts with float() and
    never touches json at all.
    """
    parsed = extract_json('{"logical_consistency": NaN, "feasibility": Infinity}')
    json.dumps(parsed, allow_nan=False)  # raised ValueError before the fix


def test_safe_float_returns_the_default_for_nan_not_the_upper_bound() -> None:
    """Why D2 mattered: every comparison against NaN is False, so clamping
    returned max_val and a malformed score read as a perfect one."""
    assert safe_float(float("nan")) == 0.0
    assert safe_float(float("inf")) == 0.0
    assert safe_float(float("-inf")) == 0.0


def test_a_non_finite_token_scores_zero_not_ten_end_to_end() -> None:
    """Boundary: the surviving raw token must still score as the default."""
    parsed = extract_json('{"logical_consistency": NaN}')
    assert safe_float(parsed["logical_consistency"]) == 0.0


def test_safe_float_still_clamps_finite_values() -> None:
    """No-regression: the bounds still apply to ordinary numbers."""
    assert safe_float(5.0) == 5.0
    assert safe_float(99.0) == 10.0
    assert safe_float(-4.0) == 0.0
    assert safe_float("not a number") == 0.0


# ── Defect hunt 2026-12-26: malformed replies that lost or changed their data ──

def _generate_file(reply: str) -> dict:
    """The coding method's file generation, with *reply* as the model's answer."""
    from reasoner.application.flows.coding_phases import run_coding_generate_phase
    from reasoner.domain.pipeline_state import PipelineState

    state = PipelineState(problem="Write a parser")
    state.coding_state["files_to_generate"] = [{"path": "a.py"}]
    services = SimpleNamespace(call_llm=AsyncMock(return_value=(reply, {})), log=lambda *a, **k: None)
    asyncio.run(run_coding_generate_phase(state, services))
    return state.coding_state["generated_files"][0]


def _fuse(reply: str) -> dict:
    """The classification phase of every method, with *reply* as the model's answer."""
    from reasoner.application.pipeline import ReasonerPipeline
    from reasoner.domain.pipeline_state import PipelineState

    pipeline = object.__new__(ReasonerPipeline)
    pipeline._call_llm_cached = AsyncMock(return_value=(reply, None))
    pipeline._log = lambda *a, **k: None
    state = PipelineState(problem="Explain why the sky is blue in detail")
    asyncio.run(pipeline._phase_fusion(state))
    return state.decomposition


def test_generated_code_with_an_unescaped_regex_is_delivered_unchanged() -> None:
    r"""D1: ``\d`` is not a JSON escape. The repair path cut ``row[0]`` to ``row``."""
    reply = r'{"path": "a.py", "content": "m = re.match(\"\d+\", row[0])", "key_decisions": ["regex"]}'
    assert _generate_file(reply)["content"] == r'm = re.match("\d+", row[0])'


def test_an_invalid_escape_does_not_drop_the_other_fields() -> None:
    raw = r'{"core_analysis": "Let \(x\) be", "solutions": [{"id": 1}], "n": 3}'
    assert extract_json(raw) == {"core_analysis": r"Let \(x\) be", "solutions": [{"id": 1}], "n": 3}


def test_generated_code_with_real_line_breaks_is_delivered_unchanged() -> None:
    """D2: a model that prints real newlines inside the string, not ``\\n``."""
    reply = '{"path": "a.py", "content": "def f(row):\n\treturn row[0]\n", "key_decisions": []}'
    assert _generate_file(reply)["content"] == "def f(row):\n\treturn row[0]\n"


def test_a_line_break_in_the_answer_does_not_leave_only_an_inner_list() -> None:
    raw = '{"core_solution": "line 1\nline 2", "steps": [{"p": 1}]}'
    assert extract_json(raw) == {"core_solution": "line 1\nline 2", "steps": [{"p": 1}]}


@pytest.mark.parametrize("raw", [
    r'{"a": "tab\tquote\" slash\\ uni\u00e9 \/", "b": 1,}',
    r'{"a": "C:\\dir\\new", "b": "it\'s",}',
])
def test_valid_escapes_survive_the_escape_repair(raw: str) -> None:
    expected = json.loads(raw.replace(",}", "}").replace(r"\'", "'"))
    assert extract_json(raw) == expected


def test_a_cut_reply_keeps_its_records_apart_when_code_holds_a_brace() -> None:
    """D3: the bracket count of the repaired text included braces inside strings."""
    raw = (
        '{"candidates": [{"id": 1, "code": "if (x) }"}, {"id": 2, "text": "good"}, '
        '{"id": 3, "text": "cut her'
    )
    assert extract_json(raw) == {"candidates": [
        {"id": 1, "code": "if (x) }"}, {"id": 2, "text": "good"}, {"id": 3},
    ]}


def test_a_long_valid_reply_is_not_cut() -> None:
    """D4: the length limit guards the regexes, so valid JSON must not meet it."""
    payload = {"files": [{"path": f"{i}.py", "content": "x" * 25_000} for i in range(6)]}
    assert extract_json(json.dumps(payload)) == payload


def test_the_answer_wins_over_json_inside_the_reasoning() -> None:
    """D5: the classification phase took the draft inside <think> as the reply."""
    reply = (
        '<think>Draft: {"causal_chain": [], "failure_modes": ["draft"]}</think>\n'
        '{"causal_chain": [{"step": 1}], "failure_modes": ["real"]}'
    )
    assert _fuse(reply)["failure_modes"] == ["real"]
    assert extract_json('<think>{"a": 0}</think>{"a": 1,}') == {"a": 1}
    assert extract_json('Thinking: {"a": 0}\n</think>\n{"a": 1}') == {"a": 1}


def test_a_reasoning_tag_inside_a_value_is_still_data() -> None:
    assert extract_json('{"note": "a </think> b"}') == {"note": "a </think> b"}
    assert extract_json('Sure:\n{"note": "a </think> b"}') == {"note": "a </think> b"}
    assert extract_json('```json\n{"note": "a </think> b"}\n```') == {"note": "a </think> b"}
