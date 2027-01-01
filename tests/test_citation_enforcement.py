"""MP-7: a link the run never retrieved must not reach the answer.

The synthesis citation check used to log a warning and return the text
unchanged, for every method, so a model-invented URL shipped as a citation.
"""
from __future__ import annotations

import json

import pytest

from reasoner.application.flows.synthesis_phase import (
    CITATION_REMOVED,
    enforce_citations,
    finalize_solution,
)
from reasoner.domain.citation_url import url_identity
from reasoner.domain.pipeline_state import PipelineState

_ALLOWED = {"https://ok.example/a", "https://user.example/doc"}


def test_fabricated_markdown_link_is_unlinked_and_title_kept():
    text, removed = enforce_citations("See [Fake](https://fake.example/x) now.", _ALLOWED)

    assert text == f"See Fake {CITATION_REMOVED} now."
    assert removed == ["https://fake.example/x"]


def test_allowed_links_survive_including_trailing_slash_variants():
    src = "A [one](https://ok.example/a/) and https://ok.example/a, and [two](https://user.example/doc)."

    text, removed = enforce_citations(src, _ALLOWED)

    assert text == src
    assert removed == []


def test_bare_fabricated_url_is_removed_and_allowed_one_kept():
    text, removed = enforce_citations(
        "Read https://fake.example/y or https://ok.example/a.", _ALLOWED
    )

    assert "fake.example" not in text
    assert "https://ok.example/a." in text
    assert removed == ["https://fake.example/y"]


def test_urls_inside_code_are_left_alone():
    src = "Run `curl https://api.example/v1` or:\n```\nwget https://api.example/v2\n```\n"

    text, removed = enforce_citations(src, set())

    assert text == src
    assert removed == []


def test_repeated_fabricated_url_is_reported_once():
    _, removed = enforce_citations("https://f.example/z and [t](https://f.example/z)", set())

    assert removed == ["https://f.example/z"]


class _Services:
    def __init__(self):
        self.logs: list[str] = []

    def log(self, tag, message, state=None):
        self.logs.append(message)


def _reply(prose: str, sources) -> str:
    body = json.dumps({"critical_insights": [], "sources": sources})
    return "[SOLUTION]" + prose + "[/SOLUTION]\n```json\n" + body + "\n```"


def test_finalize_removes_disallowed_links_sources_and_reports_them():
    state = PipelineState(problem="Compare these. Context: https://user.example/doc")
    state.vetted_context = [{"url": "https://ok.example/a", "summary": "s"}]
    services = _Services()
    reply = _reply(
        "Good [A](https://ok.example/a), bad [B](https://fake.example/b), mine https://user.example/doc.",
        [
            {"title": "A", "url": "https://ok.example/a"},
            {"title": "B", "url": "https://fake.example/b"},
            {"title": "No link", "url": ""},
        ],
    )

    fs = finalize_solution(reply, state, services)

    assert "fake.example" not in fs.core_solution
    assert "https://ok.example/a" in fs.core_solution
    assert "https://user.example/doc" in fs.core_solution
    assert [s["title"] for s in fs.sources] == ["A", "No link"]
    assert state.meta.provenance_report["citations_removed"] == 1
    warnings = [e for e in state.pending_events if e.get("type") == "phase_warning"]
    assert len(warnings) == 1
    assert any("Citation integrity warning" in m for m in services.logs)


def test_prism_citations_count_as_retrieved():
    state = PipelineState(problem="p")
    state.method_state.set(
        "prism", {"citations": [{"title": "T", "url": "https://prism.example/p", "snippet": "s"}]}
    )

    fs = finalize_solution(_reply("See [T](https://prism.example/p).", []), state, _Services())

    assert "https://prism.example/p" in fs.core_solution
    assert state.meta.provenance_report["citations_removed"] == 0


def test_a_retrieved_url_with_parentheses_is_kept():
    """Application audit F9: the URL pattern stopped at the first ")", so a
    Wikipedia-style link the run retrieved was truncated and unlinked."""
    from reasoner.application.flows.synthesis_phase import enforce_citations

    url = "https://en.wikipedia.org/wiki/Foo_(bar)"
    text = f"See [Foo]({url}) and ({url}) too."

    out, removed = enforce_citations(text, {url})

    assert (out, removed) == (text, [])


def test_a_retrieved_url_with_brackets_is_kept():
    """A query string's ``ids[]=1`` is part of the URL; an unbalanced "]" is prose."""
    from reasoner.application.flows.synthesis_phase import enforce_citations

    url = "https://api.example.com/q?ids[]=1&ids[]=2"
    text = f"See [docs]({url}) and [source: {url}]."

    assert enforce_citations(text, {url}) == (text, [])


# ── hunt 2026-12-31 #5: genuine links were removed as inventions ──────

_PAGE = "https://ex.com/a_b"


@pytest.mark.parametrize("style", [
    "**%s**", "*%s*", "_%s_", "<%s>", '"%s"', "“%s”", "«%s»", "|%s|", "(%s)", "%s.", "%s…",
    "%s—see", "%s。", "%s/", "%s#section", "%s?utm_source=x&gclid=1", "%s's", "%s<br>",
    "[T](%s)", "[T](<%s>)", '[T](%s "Title")', "[T](%s#part)",
])
def test_every_way_of_writing_a_retrieved_link_is_kept(style):
    text = f"See {style % _PAGE} for more."
    assert enforce_citations(text, {url_identity(_PAGE)}) == (text, [])


@pytest.mark.parametrize("url", [
    "https://ex.com/other", "https://evil.com/a_b", f"{_PAGE}?id=2", "https://ex.com/A_B",
    "https://ex.com.evil.com/a_b", "https://ex.com@evil.com/a_b", "https://ex.com/a_b/c",
])
@pytest.mark.parametrize("style", ["%s", "**%s**", "<%s>", "[T](%s)", '[T](%s "Title")'])
def test_a_different_page_is_still_removed(url, style):
    text, removed = enforce_citations(f"See {style % url} for more.", {url_identity(_PAGE)})
    assert "://" not in text
    assert removed == [url]


@pytest.mark.parametrize(("a", "b"), [
    ("HTTPS://EX.com/a", "https://ex.com/a"),
    ("https://ex.com/Michelson–Morley", "https://ex.com/Michelson%E2%80%93Morley"),
    ("https://ex.com/?q=1&utm_medium=mail", "https://ex.com/?q=1"),
])
def test_two_spellings_of_one_page(a, b):
    assert url_identity(a) == url_identity(b)


@pytest.mark.parametrize("url", [
    "https://[::1", "https://", "", "https://ex.com/a%3Fb", "https://ex.com/100%25", "https://e.x/a's",
])
def test_identity_is_stable_and_never_raises(url):
    assert url_identity(url_identity(url)) == url_identity(url)


def test_an_encoded_question_mark_is_not_a_query():
    assert url_identity("https://ex.com/a%3Fid=2") != url_identity("https://ex.com/a?id=2")


def test_a_verified_claim_keeps_its_label_when_the_link_has_a_fragment():
    from reasoner.application.services.evidence_service import apply_promotion_rules
    from reasoner.domain.core_types import EvidenceBundle

    bundle = EvidenceBundle(label="VERIFIED", source="search", evidence_refs=[f"{_PAGE}#s2"])
    kept = apply_promotion_rules({"c": bundle}, {url_identity(_PAGE)})
    assert kept["c"].label == "VERIFIED"


def test_link_scan_is_linear():
    import time

    start = time.perf_counter()
    enforce_citations("[" * 100_000 + "https://(" * 10_000 + "`" * 50_000 + "\n```" * 20_000, set())
    assert time.perf_counter() - start < 1.0


# ── hunt 2026-12-31 #5: code is part of the answer ────────────────────

_CODE = "```python\ntok = '<mask>'\n\n\n\nprint(tok, '[INST]')\n```"


def test_cleaning_leaves_code_alone():
    from reasoner.core.sanitization import clean_llm_artifacts

    src = f"Use `<mask>` here.<|im_end|>\n\n\n\n{_CODE}\n\n\n\nDone.</s><pad>"
    out = clean_llm_artifacts(src)
    assert out == f"Use `<mask>` here.\n\n{_CODE}\n\nDone.</s>"


def test_an_unclosed_fence_is_code_to_the_end_but_a_stray_one_is_not():
    from reasoner.core.sanitization import map_prose

    assert map_prose("a\n```py\n  b", str.upper) == "A\n```py\n  b"
    assert map_prose("a ``` b", str.upper) == "A ``` B"
    assert map_prose("a\n  ```\nb\n  ```\nc `d` e", str.upper) == "A\n  ```\nb\n  ```\nC `d` E"


def test_a_plain_text_reply_keeps_its_code_and_loses_only_its_own_data():
    example = '```json\n{"name": "demo"}\n```'
    answer = f"Run `npm i`:\n\n{_CODE}\n\nThen write:\n\n{example}"
    broken = '```json\n{"critical_insights": ["x",\n```'
    state = PipelineState(problem="q")
    solution = finalize_solution(f"{answer}\n\n{broken}", state, _Services())
    assert solution.core_solution == answer


async def test_streamed_pieces_join_to_the_answer():
    from types import SimpleNamespace

    from reasoner.api.execution.sse_observer import SseRunObserver

    core = "First point.  Second one!\n\n## Costs\nIs it 1.5? Yes.\n- a.\n"
    sent = []

    async def emit(event):
        sent.append(event["text"])

    observer = SimpleNamespace(sse_emit=emit)
    state = SimpleNamespace(final_solution=SimpleNamespace(core_solution=core))
    await SseRunObserver._stream_synthesis_sentences(observer, state)
    assert len(sent) > 3
    assert "".join(sent) == core
