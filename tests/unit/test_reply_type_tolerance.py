"""A model reply is untrusted input: an odd type or a malformed text costs that value.

Hunt 2026-12-31 #9 and #10. One oddly typed field ended a paid run (``"language":
["English"]``, ``"test_files": ["tests/test_app.py"]``), and one malformed reply
held the event loop for seconds. No model or network call is made here.
"""

from __future__ import annotations

import asyncio
import json
import random
import re
import time
from types import SimpleNamespace

import httpx
import pytest

from reasoner.application.flows.runner import resolve_phases
from reasoner.application.pipeline import ReasonerPipeline
from reasoner.core.exceptions import PhaseError
from reasoner.core.parsing import (
    coerce_bool,
    coerce_records,
    coerce_str,
    coerce_str_list,
    coerce_text,
    extract_json,
    extract_json_any,
    extract_solution_prose,
    strip_perplexity_citations,
    strip_reasoning_tags,
)
from reasoner.core.sanitization import sanitize_for_logging
from reasoner.domain.models import PerspectiveRegistry, PerspectiveType
from reasoner.domain.pipeline_state import PipelineState
from reasoner.domain.preset_registry import PRESETS
from reasoner.utils.json_safe import JSONDepthExceededError, safe_json_loads

# ── Every method, on replies with some fields of the wrong type ───────

_WORDS = ("cost risk", "Paris is a strong market", "first do X then Y")
_FIELD = re.compile(r'"(\w{2,40})"\s*:\s*(\[\s*\{|\[|\{|"|[\d<]|true|false)')
_KINDS = {"[": "words", "{": "dict", '"': "word", "t": "flag", "f": "flag"}
_ODD = (None, 0, 7, -3, 0.5, True, "7/10", "high", "", [], {}, [[1, 2], None, "x", {"a": None}],
        "cost risk", ["cost risk", "x"], {"a": 1}, [7], [True, "x"])
# What a run raises itself when a phase has nothing to work with.
_CRASH = re.compile(r"TypeError|AttributeError|KeyError|IndexError|object is not|has no attribute"
                    r"|not subscriptable|unhashable|expected str|not iterable")


class _OddRouter:
    """Answers with the fields each prompt asks for, some of them of an odd type."""

    routing_table: dict = {}

    def __init__(self, seed: int, rate: float) -> None:
        self._rng = random.Random(seed)
        self._rate = rate

    def _value(self, kind: str, fields: dict[str, str], depth: int):
        if self._rng.random() < self._rate:
            return self._rng.choice(_ODD)
        if kind == "word" or depth >= 2:
            return self._rng.choice(_WORDS)
        if kind == "words":
            return [self._rng.choice(_WORDS) for _ in range(2)]
        if kind == "number":
            return self._rng.choice([1, 0.5, 7])
        if kind == "flag":
            return True
        if kind == "records":
            return [self._record(fields, depth + 1) for _ in range(2)]
        return self._record(fields, depth + 1)

    def _record(self, fields: dict[str, str], depth: int = 0) -> dict:
        if depth and len(fields) > 15:  # nesting every field in every field is megabytes
            fields = dict(self._rng.sample(sorted(fields.items()), 15))
        return {name: self._value(kind, fields, depth) for name, kind in fields.items()}

    async def call(self, role, system_prompt, user_prompt, **kwargs):
        fields: dict[str, str] = {}
        # The example after the last "JSON" is what this prompt asks for; earlier
        # ones quote the replies of other phases.
        example = user_prompt.rpartition("JSON")[2] if "JSON" in user_prompt else ""
        found = _FIELD.findall(example) or _FIELD.findall(f"{system_prompt}\n{user_prompt}")
        for name, head in found:
            kind = "records" if head[0] == "[" and "{" in head else _KINDS.get(head[0], "number")
            fields.setdefault(name, kind)
        text = json.dumps(self._record(fields)) if fields else f"{_WORDS[1]}. " * 5
        return text, {"model": "fake", "input_tokens": 1, "output_tokens": 1}

    def get(self, role):
        return self

    @property
    def primary(self):
        return self

    model = "fake"

    def describe(self):
        return {"[primary]": "fake"}


_BUDGET_PRESETS = sorted(
    {
        p["method"]: name for name, p in PRESETS.items()
        if name.endswith("-budget") and "western" not in name
    }.values()
)


@pytest.fixture
def offline(monkeypatch):
    from reasoner.application.flows import runner
    from reasoner.infrastructure.llm.router import ProviderRouter

    async def no_wait(seconds):
        """The pause before a phase is tried again."""

    monkeypatch.setattr(runner, "asyncio", SimpleNamespace(**{**vars(asyncio), "sleep": no_wait}))

    async def no_network(transport, request):
        raise httpx.ConnectError("no network in this test", request=request)

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", no_network)

    def install(router):
        # The quality judge builds its own router; it gets odd replies too.
        monkeypatch.setattr(ProviderRouter, "from_model_ids", lambda *a, **k: router)
        return router

    return install


@pytest.mark.parametrize("preset", _BUDGET_PRESETS)
async def test_no_method_crashes_on_an_oddly_typed_reply(preset, offline):
    for seed in range(6):
        router = offline(_OddRouter(seed, rate=0.05 + 0.05 * seed))
        pipeline = ReasonerPipeline(router=router, preset_name=preset, verbose=False)
        state = pipeline.initial_state = PipelineState(problem="q", preset_name=preset)
        state._no_cache = True  # or one seed replays the replies of another
        try:
            state = await pipeline.run(f"Should bakery {seed} open on Sundays?")
        except (PhaseError, RuntimeError) as exc:
            assert not _CRASH.search(f"{exc!r} {exc.__cause__!r}"), (seed, exc)
        assert [e for e in state.errors if _CRASH.search(str(e))] == [], seed
        strategy = pipeline.flow_factory.get_strategy(PRESETS[preset]["method"])
        for step in resolve_phases(strategy, state):
            step.serializer(state)


# ── The safety net: a check or a view never ends a run ────────────────


async def test_a_quality_rule_that_raises_counts_as_not_judged(monkeypatch):
    from reasoner.quality import criteria
    from reasoner.quality.monitor import PhaseMonitor

    def broken(state):
        raise KeyError("x")

    monkeypatch.setitem(criteria._RULES, "Synthesis", broken)
    state = PipelineState(problem="q")
    result = await PhaseMonitor(router=None).evaluate("Synthesis", state)
    assert result.passed and result.score is None
    assert any("quality.rule" in d for d in state.degradations)


async def test_a_serializer_that_raises_marks_the_phase_degraded():
    from unittest.mock import AsyncMock, MagicMock

    from reasoner.api.execution.sse_observer import SseRunObserver
    from reasoner.application.flows.base import PhaseStep

    def broken(state):
        raise AttributeError("'str' object has no attribute 'get'")

    stream = SimpleNamespace(both=AsyncMock(), emit=AsyncMock(), persist=AsyncMock())
    emitter = MagicMock()
    emitter.pop_pending_events.return_value = []
    observer = SseRunObserver(stream, router=MagicMock(), emitter=emitter, preset_name="p")
    state = PipelineState(problem="q")
    await observer.on_phase_complete(PhaseStep(4, "Tests", None, broken), state, 0.1, None)

    [frame] = [c.args[0] for c in stream.both.await_args_list]
    assert (frame["type"], frame["data"]["status"]) == ("phase_complete", "degraded")
    assert any("sse.serializer" in d for d in state.degradations)


# ── Coercion ──────────────────────────────────────────────────────────


@pytest.mark.parametrize(("value", "expected"), [
    ("tests/a.py", [{"path": "tests/a.py"}]),
    (["a", {"path": "b", "n": 1}], [{"path": "a"}, {"path": "b", "n": 1}]),
    ([{"path": ["b"], "n": 1}], [{"path": "", "n": 1}]),
    ([None, 3, True, " ", ["x"]], []),
    ({"path": "a"}, [{"path": "a"}]),
    (None, []),
])
def test_coerce_records(value, expected):
    assert coerce_records(value, "path") == expected


@pytest.mark.parametrize(("value", "expected"), [
    (True, True), ("true", True), ("Yes", True), (1, True),
    (False, False), ("false", False), ("no", False), (0, False), (None, False), ([1], False),
])
def test_coerce_bool(value, expected):
    assert coerce_bool(value) is expected


def test_coerce_text():
    assert [coerce_str(v, "d") for v in (" a ", 7, None, ["a"])] == ["a", "d", "d", "d"]
    assert coerce_str_list(["a", 7, None, " ", "b"]) == ["a", "b"]
    assert coerce_bool("perhaps", default=True) is True
    assert [coerce_text(v) for v in (" a ", None, {}, ["x = 1", "y"], {"a": "é"})] == [
        " a ", "", "", "x = 1\ny", '{"a": "é"}'
    ]


@pytest.mark.parametrize("value", [7, None, ["constructive"], {"a": 1}, True, "nobody"])
def test_an_unknown_perspective_is_always_a_value_error(value):
    with pytest.raises(ValueError, match="Unknown perspective"):
        PerspectiveRegistry.coerce(value)


def test_known_perspectives_still_pass():
    assert PerspectiveRegistry.coerce("systemic") is PerspectiveType.SYSTEMIC
    assert PerspectiveRegistry.coerce(PerspectiveType.SYSTEMIC) is PerspectiveType.SYSTEMIC


# ── Parsing: bounded time, and the errors callers handle ──────────────

_N = 100_000


@pytest.mark.parametrize(("fn", "text"), [
    (strip_reasoning_tags, "<think>" * (_N // 7)),
    (strip_reasoning_tags, "<reasoning>" * (_N // 11)),
    (strip_perplexity_citations, " " * _N + "x"),
    (extract_solution_prose, "[SOLUTION]" + " " * _N),
    (extract_solution_prose, "[SOLUTION]" * (_N // 10)),
    (extract_json_any, "```" + "\n" * _N),
    (extract_json_any, "```json\n" * (_N // 8)),
    (extract_json_any, "{" + '"a": "b" x ' * (_N // 11)),
    (extract_json_any, "{" + '"a": [ ' * (_N // 7)),
    (extract_json_any, "{" + '"a": 1 ' * (_N // 7)),
    (extract_json_any, "[" * _N),
    (extract_json_any, '{"a": ' + "9" * 50_000 + "}"),
    (sanitize_for_logging, "eyJ" * (_N // 3)),
    (sanitize_for_logging, "eyJ." * (_N // 4)),
], ids=lambda v: v[:12] if isinstance(v, str) else v.__name__)
def test_a_malformed_reply_is_read_in_bounded_time(fn, text):
    start = time.perf_counter()
    fn(text)
    assert time.perf_counter() - start < 2.0


def test_the_decoders_own_limits_are_the_errors_callers_handle():
    with pytest.raises(JSONDepthExceededError):
        safe_json_loads("[" * 200_000 + "]" * 200_000)
    with pytest.raises(json.JSONDecodeError):
        safe_json_loads("9" * 5_000)


def test_a_large_malformed_object_still_gives_its_fields():
    text = "{" + ", ".join(f'"k{i}": "say "hi" {i}"' for i in range(500)) + " oops"
    assert extract_json_any(text)["k498"] == 'say "hi" 498'


# ── Parsing slips ─────────────────────────────────────────────────────


@pytest.mark.parametrize(("raw", "expected"), [
    ('Code:\n```python\nx = {"a": 2}\n```\nReply:\n```json\n{"b": 1}\n```', {"b": 1}),
    ('```json\n{}\n```\nThen:\n```json\n{"b": 1}\n```', {"b": 1}),
    ('```json\n{}\n```', {}),
    ('{"a": "see ```json\\n[1, 2]\\n``` ok"}', {"a": "see ```json\n[1, 2]\n``` ok"}),
    ('Reply:\n```json\n{"a": "use ```x``` here"}\n```', {"a": "use ```x``` here"}),
])
def test_the_right_fence_is_read(raw, expected):
    assert extract_json(raw) == expected


@pytest.mark.parametrize(("raw", "expected"), [
    (r"\frac{1}{2} \times \beta \theta \rho \neq \text{x}",
     r"\frac{1}{2} \times \beta \theta \rho \neq \text{x}"),
    (r"line\nnew\ttab\r\nend", "line\nnew\ttab\r\nend"),
    (r"C:\\temp\\frac \\beta", r"C:\temp\frac \beta"),
    (r"one\nequal two\tthen\trho\text", "one\nequal two\tthen\trho\text"),
])
def test_latex_keeps_its_backslash(raw, expected):
    assert extract_json('{"a": "' + raw + '"}') == {"a": expected}


@pytest.mark.parametrize("flag", ["false", "no", None])
def test_a_premise_marked_false_is_not_load_bearing(flag):
    from reasoner.core.parsing import _parse_premises

    [premise] = _parse_premises([{"text": "t", "origin": "user_stated", "load_bearing": flag}])
    assert premise.load_bearing is False


def test_a_token_is_redacted_inside_a_longer_run():
    logged = sanitize_for_logging("GET x_eyJhbGci.eyJzdWIi.sig, www.example.com")
    assert logged == "GET x_***JWT_REDACTED***, www.example.com"
