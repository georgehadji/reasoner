"""Writing phase logic."""

from __future__ import annotations

import logging
import re

import reasoner.phases as phases
from reasoner.application.flows.base import WorkflowServices
from reasoner.application.flows.synthesis_phase import (
    _allowed_citation_urls,
    enforce_citations,
)
from reasoner.core.degrade import degraded
from reasoner.core.exceptions import EmptyReplyError, is_run_fatal
from reasoner.domain.citation_url import MARKDOWN_LINK_RE, url_identity
from reasoner.domain.core_types import SolutionCandidate
from reasoner.domain.pipeline_state import PipelineState
from reasoner.models import PerspectiveType
from reasoner.parsing import coerce_list, coerce_text, extract_json

logger = logging.getLogger(__name__)

def _extract_markdown_source_links(text: str) -> list[dict[str, str]]:
    seen: set[str] = set()
    links: list[dict[str, str]] = []
    for title, url in MARKDOWN_LINK_RE.findall(text or ""):
        clean_url = url.strip()
        if clean_url in seen:
            continue
        seen.add(clean_url)
        links.append({"title": title.strip(), "url": clean_url})
    return links

def _normalize_sources_cited(
    raw_sources: list[object],
    extracted_links: list[dict[str, str]],
) -> list[dict[str, str]]:
    extracted_by_url = {link["url"]: link for link in extracted_links if link.get("url")}
    normalized: list[dict[str, str]] = []
    seen_urls: set[str] = set()

    for item in raw_sources:
        if isinstance(item, dict):
            url = str(item.get("url", "")).strip()
            title = str(item.get("title", "")).strip() or extracted_by_url.get(url, {}).get("title", url)
        elif isinstance(item, str):
            url = item.strip()
            title = extracted_by_url.get(url, {}).get("title", url)
        else:
            continue

        if not url or url in seen_urls:
            continue
        seen_urls.add(url)
        normalized.append({"title": title or url, "url": url})

    return normalized

async def run_writing_source_retrieval_phase(state: PipelineState, services: WorkflowServices) -> None:
    """Retrieve sources to ground article writing."""
    # Pre-draft augmentation runs here rather than in WritingFlow.execute(), for
    # the same reason ArticleFlow moved its own (article_phases.py:79-86): only
    # the CLI ever called execute(), so on the web this pass never happened at
    # all. Guarded on the key it produces, because a quality-gate retry of this
    # phase would otherwise pay for it a second time.
    if "pre_research_insights" not in state.writing_state:
        from reasoner.application.flows.augmentation import run_augmentation
        await run_augmentation(state, services.call_llm, services.log)

    services.log("WRITING", "Retrieving sources for article...", state)
    try:
        raw_plan, meta = await services.call_llm(
            role="primary",
            system_prompt=phases.ARTICLE_RETRIEVAL_PLAN_SYSTEM,
            user_prompt=phases.article_retrieval_plan_prompt(state),
            state=state
        )

        # Sonar native path: parse inline citations
        model_used = (meta or {}).get("model", "")
        is_sonar = "sonar" in model_used.lower() or "perplexity" in model_used.lower()

        if is_sonar:
            from reasoner.application.flows.article_phases import _parse_sonar_citations
            sources = _parse_sonar_citations(raw_plan)
            if sources:
                state.writing_state["retrieved_sources"] = sources
                services.log("WRITING", f"Sonar retrieved {len(sources)} sources.", state)
                return

        # Standard path: JSON queries → external search
        plan = extract_json(raw_plan)
        queries = coerce_list(plan.get("queries"))[:5]

        from reasoner.infrastructure.search.discovery import get_search_client_for_method
        from reasoner.presets import get_preset_price_tier
        tier = get_preset_price_tier(state.preset_name) or "budget"
        client, _ = await get_search_client_for_method("article", tier, source_type="general")

        import asyncio as _asyncio
        async def _search(q):
            try: return await client.search(q, num_results=5)
            except Exception as exc:
                return degraded("writing.source_search", [], exc=exc, state=state)

        results = await _asyncio.gather(*[_search(q) for q in queries], return_exceptions=True)
        flattened = []
        seen = set()
        for r_list in results:
            if isinstance(r_list, list):
                for r in r_list:
                    url = r.get("url", "")
                    if url not in seen:
                        seen.add(url)
                        flattened.append(r)

        state.writing_state["retrieved_sources"] = flattened
        if flattened:
            services.log("WRITING", f"Found {len(flattened)} sources.", state)
    except Exception as e:
        services.log("WRITING", f"Source retrieval failed: {e}", state)
        degraded(
            "writing.source_phase", None, exc=e, state=state,
            detail="no web sources found",
        )


async def run_writing_outline_phase(state: PipelineState, services: WorkflowServices) -> None:
    services.log("WRITING", "Generating article outline from sources...", state)
    raw, _ = await services.call_llm(
        role="writing_outline",
        system_prompt=phases.WRITING_OUTLINE_SYSTEM,
        user_prompt=phases.writing_outline_prompt(state),
        state=state,
    )
    try:
        data = extract_json(raw)
    except Exception as exc:
        services.log("WRITING", f"Outline parse error: {exc}", state)
        state.errors.append(f"Writing outline: parse error: {exc}")
        data = {}

    state.writing_state["outline"] = coerce_list(data.get("outline"))
    state.writing_state["suggested_title"] = coerce_text(data.get("suggested_title"))
    state.writing_state["total_word_count"] = data.get("total_word_count", 0)
    services.log(
        "WRITING",
        f"Outline complete: {len(state.writing_state['outline'])} sections, "
        f"title='{state.writing_state['suggested_title']}'",
        state,
    )

async def run_writing_draft_phase(state: PipelineState, services: WorkflowServices) -> None:
    services.log("WRITING", "Drafting article from outline and sources...", state)
    raw, _ = await services.call_llm(
        role="writing_draft",
        system_prompt=phases.WRITING_DRAFT_SYSTEM,
        user_prompt=phases.writing_draft_prompt(state),
        state=state,
    )
    try:
        data = extract_json(raw)
    except Exception as exc:
        services.log("WRITING", f"Draft parse error: {exc}", state)
        state.errors.append(f"Writing draft: parse error: {exc}")
        data = {}

    article = data.get("article") if isinstance(data, dict) else ""
    if not isinstance(article, str) or not article.strip():
        # Fact-check and assembly would work on nothing (method audit 4, finding 20).
        raise EmptyReplyError("The draft reply held no article", phase=3, phase_name="Draft")
    state.writing_state["article"] = article
    state.writing_state["abstract"] = coerce_text(data.get("abstract"))
    state.writing_state["draft_word_count"] = data.get("word_count", 0)
    state.writing_state["sections_written"] = coerce_list(data.get("sections_written"))
    services.log(
        "WRITING",
        f"Draft complete: {state.writing_state.get('draft_word_count', 0)} words, "
        f"{len(state.writing_state.get('sections_written', []))} sections",
        state,
    )

def _factcheck_fails(ws: dict) -> bool:
    """True when the latest fact-check's own verdict is a rewrite or a high hallucination risk.

    Not any single UNVERIFIED claim: fact-checkers list some on nearly every
    draft, so that would pay for a rewrite and flag a failure on most runs.
    """
    if str(ws.get("needs_rewrite", "")).strip().lower() == "true":
        return True
    return str(ws.get("hallucination_risk", "")).strip().lower() == "high"


async def _rewrite_flagged_claims(state: PipelineState, services: WorkflowServices) -> bool:
    """One rewrite that cites or removes the flagged claims. False if nothing usable came back."""
    try:
        raw, _ = await services.call_llm(
            role="writing_draft",
            system_prompt=phases.WRITING_FACTCHECK_REWRITE_SYSTEM,
            user_prompt=phases.writing_factcheck_rewrite_prompt(state),
            state=state,
        )
        article = str(extract_json(raw).get("article", "") or "").strip()
    except Exception as exc:
        if is_run_fatal(exc):
            raise
        services.log("WRITING", f"Fact-check rewrite failed: {exc}", state)
        state.errors.append(f"Writing fact-check rewrite: {exc}")
        return False
    if not article:
        services.log("WRITING", "Fact-check rewrite returned no article; keeping the draft.", state)
        return False
    state.writing_state["article"] = article
    return True


async def run_writing_factcheck_phase(state: PipelineState, services: WorkflowServices) -> None:
    """Fact-check the draft; if it fails, rewrite once and fact-check once more.

    The draft and assemble prompts ask the model not to hallucinate, but nothing
    acted on the fact-check verdict. Both reports are kept in factcheck_reports;
    the top-level keys describe the latest one.
    """
    ws = state.writing_state
    reports = [await _run_factcheck_pass(state, services)]
    if _factcheck_fails(ws):
        services.log("WRITING", "Fact-check flagged unverified claims; rewriting once...", state)
        if await _rewrite_flagged_claims(state, services):
            try:
                reports.append(await _run_factcheck_pass(state, services))
            except Exception as exc:
                if is_run_fatal(exc):
                    raise
                ws["factcheck_parsed"] = False
                services.log("WRITING", f"Fact-check re-run failed: {exc}", state)
                state.errors.append(f"Writing fact-check re-run: {exc}")
    ws["factcheck_reports"] = reports
    # Still failing after the one rewrite, or the last check produced no
    # verdict: the run goes on, but says so. An unparsed check is not a pass.
    ws["verification_failed"] = not ws.get("factcheck_parsed", False) or _factcheck_fails(ws)
    if ws["verification_failed"]:
        msg = (
            "Writing fact-check: article failed verification "
            f"(risk={ws.get('hallucination_risk', 'unknown')}, "
            f"checks={len(reports)}, last check parsed={ws.get('factcheck_parsed', False)})"
        )
        services.log("WRITING", msg, state)
        state.errors.append(msg)


async def _run_factcheck_pass(state: PipelineState, services: WorkflowServices) -> dict:
    services.log("WRITING", "Fact-checking article against sources...", state)
    raw, _ = await services.call_llm(
        role="writing_factcheck",
        system_prompt=phases.WRITING_FACTCHECK_SYSTEM,
        user_prompt=phases.writing_factcheck_prompt(state),
        state=state,
    )
    try:
        data = extract_json(raw)
    except Exception as exc:
        services.log("WRITING", f"Fact-check parse error: {exc}", state)
        state.errors.append(f"Writing fact-check: parse error: {exc}")
        data = {}
    state.writing_state["factcheck_parsed"] = bool(data)

    state.writing_state["factcheck_reviews"] = coerce_list(data.get("paragraph_reviews"))
    state.writing_state["overall_confidence"] = data.get("overall_confidence", 0.0)
    state.writing_state["hallucination_risk"] = data.get("hallucination_risk", "unknown")
    state.writing_state["fc_recommendations"] = coerce_list(data.get("recommendations"))
    state.writing_state["needs_rewrite"] = data.get("needs_rewrite", False)
    services.log(
        "WRITING",
        f"Fact-check complete: confidence={state.writing_state.get('overall_confidence', 0.0)}, "
        f"risk={state.writing_state.get('hallucination_risk', 'unknown')}, "
        f"needs_rewrite={state.writing_state.get('needs_rewrite', False)}",
        state,
    )
    return data

async def run_writing_assemble_phase(state: PipelineState, services: WorkflowServices) -> None:
    services.log("WRITING", "Assembling final article with fact-check feedback...", state)
    raw, _ = await services.call_llm(
        role="writing_assemble",
        system_prompt=phases.WRITING_ASSEMBLE_SYSTEM,
        user_prompt=phases.writing_assemble_prompt(state),
        state=state,
    )
    try:
        data = extract_json(raw)
    except Exception as exc:
        services.log("WRITING", f"Assembly parse error: {exc}", state)
        state.errors.append(f"Writing assemble: parse error: {exc}")
        data = {}

    # The UI serves this article above the synthesis, so it gets the same link check.
    allowed_urls = _allowed_citation_urls(state)
    # A reply that did not parse, or holds no article, keeps the draft: the
    # fact-check feedback is lost, the finished work is not. Say so.
    article = data.get("final_article") or data.get("article")
    if not isinstance(article, str) or not article.strip():
        state.errors.append(
            "Writing assemble: the reply held no final article; the draft is shown "
            "without the fact-check changes."
        )
        article = state.writing_state.get("article", "")
    final_article, removed_urls = enforce_citations(article, allowed_urls)
    for url in removed_urls:
        services.log("WRITING", f"Citation integrity warning: {url} not retrieved", state)
    extracted_links = _extract_markdown_source_links(final_article)
    if extracted_links and "## Sources" not in final_article:
        final_article = final_article.rstrip() + "\n\n## Sources\n" + "\n".join(
            f"- [{link['title'] or link['url']}]({link['url']})" for link in extracted_links
        )
    normalized_sources = [
        s for s in _normalize_sources_cited(coerce_list(data.get("sources_cited")), extracted_links)
        if url_identity(s["url"]) in allowed_urls
    ]
    state.writing_state["final_article"] = final_article
    state.writing_state["final_abstract"] = (
        data.get("abstract") or state.writing_state.get("abstract", "")
    )
    state.writing_state["final_changes"] = coerce_list(data.get("changes_made"))
    state.writing_state["sources_cited"] = normalized_sources or extracted_links
    state.writing_state["confidence_notice"] = coerce_text(data.get("confidence_notice"))
    state.writing_state["final_word_count"] = data.get("word_count", 0)

    # Feed final article into candidates for synthesis
    state.candidates.append(SolutionCandidate(
        perspective=PerspectiveType.CONSTRUCTIVE,
        content=final_article,
        key_insights=state.writing_state.get("final_changes", []),
        model_used="",
    ))
    services.log(
        "WRITING",
        f"Assembly complete: {state.writing_state.get('final_word_count', 0)} words, "
        f"{len(state.writing_state.get('sources_cited', []))} sources cited",
        state,
    )
