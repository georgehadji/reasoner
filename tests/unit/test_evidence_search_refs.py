"""source="search" keeps VERIFIED only when a ref is a URL the run retrieved."""

import json
import re
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from openai.types.chat import ChatCompletion

from reasoner.application.flows.synthesis_phase import (
    _allowed_citation_urls,
    _retrieved_urls,
    enforce_citations,
    finalize_solution,
)
from reasoner.application.services.evidence_service import apply_promotion_rules
from reasoner.core.parsing import parse_evidence_bundles
from reasoner.domain.core_types import EvidenceBundle
from reasoner.domain.pipeline_state import PipelineState
from reasoner.infrastructure.search.discovery import PerplexitySearchClient
from reasoner.phases import _universal, iterative_critique, self_refine
from reasoner.phases._universal import SYNTHESIS_SYSTEM, synthesis_prompt
from reasoner.phases.article import (
    article_draft_prompt,
    article_outline_prompt,
    article_verify_prompt,
)
from reasoner.phases.writing import writing_outline_prompt


def _b(refs):
    return {"c": EvidenceBundle(label="VERIFIED", source="search", evidence_refs=refs)}


def test_search_with_retrieved_url_stays_verified():
    out = apply_promotion_rules(_b(["https://x.org/a/"]), {"https://x.org/a"})
    assert out["c"].label == "VERIFIED"


def test_search_with_invented_url_downgraded():
    out = apply_promotion_rules(_b(["https://fake.example/z"]), {"https://x.org/a"})
    assert out["c"].label == "HYPOTHESIS"


def test_search_with_no_refs_downgraded():
    assert apply_promotion_rules(_b([]), {"https://x.org/a"})["c"].label == "HYPOTHESIS"


def test_allowed_refs_none_skips_check():
    assert apply_promotion_rules(_b([]))["c"].label == "VERIFIED"


def test_sensor_unaffected_by_refs():
    b = {"c": EvidenceBundle(label="VERIFIED", source="sensor")}
    assert apply_promotion_rules(b, set())["c"].label == "VERIFIED"


@pytest.mark.parametrize("source", ["sensor", "Sensor", "tool", None, ["search"]])
def test_model_written_source_other_than_search_never_keeps_verified(source):
    raw = {"label": "VERIFIED", "source": source, "evidence_refs": ["https://x.org/a"]}
    for shape in ({"c": raw}, [{"claim": "c", **raw}]):
        parsed = parse_evidence_bundles(shape)
        assert parsed["c"].source == "model"
        assert apply_promotion_rules(parsed, {"https://x.org/a"})["c"].label == "HYPOTHESIS"


def test_model_written_search_source_still_needs_a_retrieved_page():
    raw = {"c": {"label": "VERIFIED", "source": "search", "evidence_refs": ["https://x.org/a"]}}
    parsed = parse_evidence_bundles(raw)
    assert apply_promotion_rules(parsed, {"https://x.org/a"})["c"].label == "VERIFIED"
    assert apply_promotion_rules(parsed, set())["c"].label == "HYPOTHESIS"


def _solve(cited: str, retrieved: list[str], problem: str = "What is the deadline?"):
    """Reply with the prompt's own example, then run the real parser and label rules on it."""
    example = re.search(r'\{"claim_labels".*?\}\}\}', SYNTHESIS_SYSTEM, re.S)[0]
    reply = json.loads(example.replace("<claim>", "FINAL ANSWER: 72 hours").replace("<url>", cited))
    state = PipelineState(problem=problem, preset_name="research-premium")
    state.web_discovery_results = [{"url": u, "title": "T"} for u in retrieved]
    raw = f"[SOLUTION]72 hours, see {cited}[/SOLUTION]\n```json\n{json.dumps(reply)}\n```"
    return finalize_solution(raw, state, SimpleNamespace(log=lambda *a, **k: None))


def _labels_after_following_the_prompt(cited: str, retrieved: list[str]) -> list[str]:
    return [label.value for label in _solve(cited, retrieved).claim_labels.values()]


def test_the_prompts_evidence_example_earns_verified_only_for_a_retrieved_page():
    url = "https://x.org/a"
    assert _labels_after_following_the_prompt(url, [url]) == ["VERIFIED"]
    assert _labels_after_following_the_prompt("https://made.up/b", [url]) == ["HYPOTHESIS"]
    assert _labels_after_following_the_prompt(url, []) == ["HYPOTHESIS"]


def test_every_method_with_its_own_synthesis_prompt_gets_the_evidence_format():
    for system in (iterative_critique.SYNTHESIS_SYSTEM, self_refine.SYNTHESIS_SYSTEM):
        assert '"evidence_refs": ["<url>"]' in system


def test_the_search_clients_placeholder_address_is_not_a_page():
    """PerplexitySearchClient makes one up when a search returns no source links."""
    placeholder = "perplexity://synthetic/gdpr_deadline"
    assert _labels_after_following_the_prompt(placeholder, [placeholder]) == ["HYPOTHESIS"]
    state = PipelineState(problem="What is the deadline?")
    state.web_discovery_results = [{"url": placeholder}, {"url": "HTTPS://x.org/a"}, {"url": None}]
    assert _allowed_citation_urls(state) == {"HTTPS://x.org/a"}


@pytest.mark.parametrize(
    ("retrieved", "label"), [([], "HYPOTHESIS"), (["https://x.org/a"], "VERIFIED")]
)
def test_a_link_in_the_question_may_be_cited_but_backs_verified_only_if_opened(retrieved, label):
    url = "https://x.org/a"
    solution = _solve(url, retrieved, problem=f"Is {url} right about the deadline?")
    assert [v.value for v in solution.claim_labels.values()] == [label]
    assert url in solution.core_solution


def _search_client(*replies: dict) -> PerplexitySearchClient:
    """The real client, answering with these messages as the openai library parses them."""
    responses = [
        ChatCompletion.model_validate({
            "id": "x", "object": "chat.completion", "created": 1, "model": "perplexity/sonar",
            "choices": [{"index": 0, "finish_reason": "stop",
                         "message": {"role": "assistant", "content": "72 hours [1].", **reply}}],
        })
        for reply in replies
    ]
    provider = MagicMock(model="perplexity/sonar", extra_body=None)
    provider.client.chat.completions.create = AsyncMock(side_effect=responses)
    with patch("reasoner.infrastructure.search.discovery._get_build_provider",
               return_value=lambda _: provider):
        return PerplexitySearchClient()


def _annotations(*urls: object) -> dict:
    return {"annotations": [
        {"type": "url_citation",
         "url_citation": {"url": u, "title": f"Title of {u}", "start_index": 0, "end_index": 0}}
        for u in urls
    ]}


async def test_links_openrouter_returns_as_annotations_are_the_sources():
    """Reading only `citations` left every OpenRouter search with a placeholder address."""
    urls = ["https://x.org/a", "https://y.org/b"]
    client = _search_client(_annotations(*urls, urls[0], "javascript:alert(1)", "https://z.org/ c"))
    [result] = await client.search("gdpr deadline")
    assert (result["url"], result["title"], result["citations"]) == (
        urls[0], "Perplexity result for: gdpr deadline", urls)

    state = PipelineState(problem="What is the deadline?", preset_name="research-premium")
    state.vetted_context = [result]
    assert _retrieved_urls(state) == set(urls)
    prompt = synthesis_prompt(state)
    assert all(url in prompt for url in urls)


async def test_searches_that_share_their_first_link_keep_separate_addresses():
    """Every flow drops a result whose address it has already seen."""
    shared, other = "https://x.org/a", "https://y.org/b"
    client = _search_client(_annotations(shared), _annotations(shared, other), {})
    found = [(await client.search(q))[0]["url"] for q in ("one", "two", "three")]
    assert found == [shared, other, "perplexity://synthetic/three"]


@pytest.mark.parametrize(("facts", "label"), [
    ([], "VERIFIED"), (None, "VERIFIED"), ([" "], "VERIFIED"),
    ("none", "VERIFIED"), (["None."], "VERIFIED"), (["N/A"], "VERIFIED"), ({}, "VERIFIED"),
    ([None], "VERIFIED"), (False, "VERIFIED"),
    (["whether the contract names a deadline"], "HYPOTHESIS"),
    ("whether the contract names a deadline", "HYPOTHESIS"),
])
def test_a_claim_that_waits_on_a_fact_the_user_did_not_give_is_not_verified(facts, label):
    """Live on 2026-12-24, "Yes, provided the risk is high" kept VERIFIED on a real source."""
    url = "https://x.org/a"
    raw = {"label": "VERIFIED", "source": "search", "evidence_refs": [url], "missing_facts": facts}
    for shape in ({"c": raw}, [{"claim": "c", **raw}]):
        bundle = apply_promotion_rules(parse_evidence_bundles(shape), {url})["c"]
        assert bundle.label == label
        assert ("contract" in bundle.untested) == (label == "HYPOTHESIS")


def test_the_final_answer_label_drops_with_its_evidence():
    url = "https://x.org/a"
    example = SYNTHESIS_SYSTEM.replace('"missing_facts": []', '"missing_facts": ["the date"]')
    with patch(f"{__name__}.SYNTHESIS_SYSTEM", example):
        assert _labels_after_following_the_prompt(url, [url]) == ["HYPOTHESIS"]


@pytest.mark.parametrize(("basis", "labels"), [
    ({"claims": ["A"], "missing_facts": []}, ["VERIFIED", "VERIFIED"]),
    (None, ["VERIFIED", "VERIFIED"]),
    ("not an object", ["VERIFIED", "VERIFIED"]),
    ({"claims": ["A"], "missing_facts": "None"}, ["VERIFIED", "VERIFIED"]),
    ({"claims": ["A"], "missing_facts": {}}, ["VERIFIED", "VERIFIED"]),
    ({"claims": ["A"], "missing_facts": ["what the firm does"]}, ["HYPOTHESIS", "VERIFIED"]),
    ({"claims": "A", "missing_facts": "what the firm does"}, ["HYPOTHESIS", "VERIFIED"]),
    # The answer cannot be told apart from the other claims, so none is safe.
    ({"claims": ["reworded"], "missing_facts": ["what the firm does"]}, ["HYPOTHESIS"] * 2),
    ({"claims": ["A", "reworded"], "missing_facts": ["what the firm does"]}, ["HYPOTHESIS"] * 2),
    ({"missing_facts": ["what the firm does"]}, ["HYPOTHESIS"] * 2),
])
def test_an_answer_to_a_narrower_question_is_not_verified(basis, labels):
    """Live on 2026-12-24, "not based solely on headcount" kept VERIFIED on an open question."""
    url = "https://x.org/a"
    proof = {"label": "VERIFIED", "source": "search", "evidence_refs": [url], "missing_facts": []}
    reply = {"claim_labels": {"A": "VERIFIED", "rule": "VERIFIED"}, "answer_basis": basis,
             "evidence": {"A": proof, "rule": proof}}
    state = PipelineState(problem="Do we need one?", preset_name="research-premium")
    state.web_discovery_results = [{"url": url, "title": "T"}]
    solution = finalize_solution(
        f"[SOLUTION]No.[/SOLUTION]\n```json\n{json.dumps(reply)}\n```",
        state, SimpleNamespace(log=lambda *a, **k: None))
    assert [label.value for label in solution.claim_labels.values()] == labels
    assert [bundle.label for bundle in solution.evidence.values()] == labels


def test_every_synthesis_prompt_asks_for_missing_facts_and_unconfirmed_premises():
    for module in (_universal, iterative_critique, self_refine):
        system = module.SYNTHESIS_SYSTEM
        assert '"missing_facts": []' in system
        assert "takes something for granted" in system
        assert '"answer_basis": {"claims": ["<claim>"], "missing_facts": []}' in system
        assert "narrower question" in system


async def _two_page_answer(first="https://blog.example/a", second="https://official.example/b"):
    [result] = await _search_client(_annotations(first, second)).search("gdpr deadline")
    return result


async def test_one_page_answer_keeps_its_title():
    [result] = await _search_client(_annotations("https://x.org/a")).search("q")
    assert result["title"] == "Title of https://x.org/a"
    assert "links_by_marker" not in result


async def test_markers_count_the_links_as_sent():
    """A dropped or repeated link must not shift the number of the ones after it."""
    a, b = "https://x.org/a", "https://y.org/b"
    [result] = await _search_client(_annotations(a, "javascript:alert(1)", a, b)).search("q")
    assert result["links_by_marker"] == {"[1]": a, "[3]": a, "[4]": b}


@pytest.mark.parametrize("field", ["vetted_context", "web_discovery_results"])
async def test_synthesis_does_not_credit_a_shared_answer_to_one_page(field):
    result = await _two_page_answer()
    state = PipelineState(problem="q", preset_name="research-premium")
    setattr(state, field, [result])
    prompt = synthesis_prompt(state)
    assert '"url": "https://blog.example/a"' not in prompt
    assert "Title of" not in prompt
    assert '"[2]": "https://official.example/b"' in prompt


@pytest.mark.parametrize("build", [
    article_outline_prompt, article_draft_prompt, article_verify_prompt, writing_outline_prompt,
])
async def test_article_links_shown_to_the_model_survive_the_link_check(build):
    result = await _two_page_answer()
    state = PipelineState(problem="q")
    state.writing_state["retrieved_sources"] = [result]
    prompt = build(state)
    assert '"[2]": "https://official.example/b"' in prompt
    assert '"url": "https://blog.example/a"' not in prompt
    text = "72 hours ([Official](https://official.example/b))"
    assert enforce_citations(text, _allowed_citation_urls(state)) == (text, [])


@pytest.mark.parametrize("bad", [12, "https://x.org/a", [None, {}, 3], True])
def test_caller_context_of_any_type_does_not_stop_the_run(bad):
    """/api/run-with-context puts the caller's items straight into the state."""
    state = PipelineState(problem="q")
    state.vetted_context = state.web_discovery_results = [
        {"url": "https://ok.example/a", "citations": bad, "links_by_marker": bad},
        {"url": 5},
    ]
    assert _retrieved_urls(state) == {"https://ok.example/a"}
    assert "https://ok.example/a" in synthesis_prompt(state)


async def test_the_prism_loop_keeps_every_page_of_an_answer(monkeypatch):
    """It kept one address per answer, so every fact was credited to that page."""
    from reasoner.application.flows import research_phases

    a, b = "https://blog.example/a", "https://official.example/b"
    client = _search_client(_annotations(a), _annotations(a, b), _annotations(a, b))
    monkeypatch.setattr(research_phases.settings, "PRISM_CLASSIFIER_ENABLED", False)
    monkeypatch.setattr(research_phases.settings, "PRISM_RESEARCHER_ENABLED", True)
    monkeypatch.setattr(research_phases.settings, "PRISM_FILE_SEARCH_ENABLED", False)
    monkeypatch.setattr(
        research_phases, "get_search_client_for_method", AsyncMock(return_value=(client, None))
    )
    planner = AsyncMock(side_effect=[
        (json.dumps({"action": "webSearch", "queries": ["one", "two"]}), {}),
        (json.dumps({"action": "done"}), {}),
    ])
    state = PipelineState(problem="q", method="research", preset_name="research-budget")
    await research_phases.run_research_web_search_phase(
        state, SimpleNamespace(log=lambda *a, **k: None, call_llm=planner)
    )

    links = '"[1]": "https://blog.example/a", "[2]": "https://official.example/b"'
    prompt = synthesis_prompt(state)
    assert f"links_by_marker: {{{links}}}" in prompt
    assert f"Perplexity result for: two — {b}" not in prompt
    assert '"[2]": "https://official.example/b"' in planner.await_args.kwargs["user_prompt"]
    # Deep Read and vetting work on this copy, so it carries the links as well.
    assert [r.get("links_by_marker") for r in state.web_discovery_results].count(None) == 1
    state.web_discovery_results = []
    assert _retrieved_urls(state) == {a, b}


def test_prism_does_not_merge_text_into_an_answer_built_on_several_pages():
    from reasoner.application.flows.prism_research import _add_citation, _Citation

    url = "https://x.org/a"
    pages = {"links_by_marker": {"[1]": url, "[2]": "https://y.org/b"}}
    citations, by_url = [], {}
    answer = _Citation(url, "Answer", "72 hours [2].", "web", pages)
    assert _add_citation(citations, by_url, answer)
    same = _Citation(url, "Answer", "72 hours [2].", "web", pages)
    assert not _add_citation(citations, by_url, same)
    assert _add_citation(citations, by_url, _Citation(url, "Page", "Page text.", "scraped"))
    assert not _add_citation(citations, by_url, _Citation(url, "Page", "More text.", "scraped"))
    assert [c.snippet for c in citations] == ["72 hours [2].", "Page text.\n\nMore text."]


def test_the_prism_block_shows_a_greek_address_as_it_is():
    """The model copies the address; an escaped one matches no retrieved page."""
    url = "https://el.wikipedia.org/wiki/Αθήνα"
    links = {"[1]": url, "[2]": "https://y.org/b"}
    state = PipelineState(problem="q", method="research", preset_name="research-budget")
    state.method_state.set("prism", {"citations": [
        {"url": url, "title": "T", "snippet": "s [1]", "links_by_marker": links},
    ]})
    assert f'"[1]": "{url}"' in synthesis_prompt(state)


async def test_a_page_the_scraper_could_not_read_is_not_a_source(monkeypatch):
    from reasoner.application.flows.prism_research import _action_scrape
    from reasoner.core.ports import scraper_port

    pages = [
        {"url": "https://x.org/a", "title": "", "content": "", "success": False},
        {"url": "https://y.org/b", "title": "B", "content": "Page text."},
    ]
    monkeypatch.setattr(scraper_port, "scrape_urls", AsyncMock(return_value=pages))
    assert [c.url for c in await _action_scrape(["a", "b"])] == ["https://y.org/b"]
