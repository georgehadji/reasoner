"""Search and vetting phase logic."""

from __future__ import annotations

import logging
import re

import httpx

import reasoner.phases as phases
from reasoner.application.flows.base import WorkflowServices
from reasoner.core.constants import YOUTUBE_OEMBED_URL, YOUTUBE_WATCH_BASE_URL
from reasoner.core.degrade import degraded
from reasoner.domain.pipeline_state import PipelineState
from reasoner.parsing import extract_json
from reasoner.phases._shared import _wrap_external_content

logger = logging.getLogger(__name__)

_YOUTUBE_URL_RE = re.compile(
    r'(?:https?://)?(?:www\.)?(?:youtube\.com/watch\?v=|youtu\.be/)([a-zA-Z0-9_-]{11})',
    re.IGNORECASE,
)

def _extract_youtube_id(text: str) -> str | None:
    match = _YOUTUBE_URL_RE.search(text)
    return match.group(1) if match else None

async def _fetch_youtube_metadata(video_id: str) -> dict | None:
    from reasoner.core.constants import TIMEOUTS
    oembed_url = YOUTUBE_OEMBED_URL
    watch_url = f"{YOUTUBE_WATCH_BASE_URL}{video_id}"
    try:
        async with httpx.AsyncClient(timeout=TIMEOUTS.WIDGET_SHORT, follow_redirects=True) as client:
            response = await client.get(
                oembed_url,
                params={"url": watch_url, "format": "json"},
            )
            if response.status_code == 200:
                data = response.json()
                return {
                    "title": data.get("title", ""),
                    "author": data.get("author_name", ""),
                    "thumbnail": data.get("thumbnail_url", ""),
                    "video_id": video_id,
                }
    except Exception as exc:
        logger.debug(f"YouTube oEmbed failed for {video_id}: {exc}")
    return None

async def enrich_problem_with_youtube(state: PipelineState, services: WorkflowServices) -> str:
    video_id = _extract_youtube_id(state.problem)
    if not video_id:
        return state.problem
    meta = await _fetch_youtube_metadata(video_id)
    if not meta:
        return state.problem
    services.log(
        "VETTING",
        f"YouTube video detected: '{meta['title']}' by {meta['author']}",
        state,
    )
    # The title and channel name are whatever the uploader typed (SEC-15), so
    # they go in as untrusted content like any other web-authored text.
    metadata = f"Title: {meta['title']}, Author: {meta['author']}, Video ID: {meta['video_id']}"
    return f"{state.problem}\n\n[YouTube Video Metadata]\n{_wrap_external_content(metadata)}"

def _enrich_query(query: str, problem: str) -> str:
    problem_lower = problem.lower()
    query_lower = query.lower()
    if "agi" in query_lower and (
        "artificial general intelligence" in problem_lower
        or "singularity" in problem_lower
        or "timeline" in problem_lower
    ):
        if "artificial general intelligence" not in query_lower:
            query += " artificial general intelligence"
    if any(k in query_lower for k in ["agi", "γενική τεχνητή νοημοσύνη", "γενική τν"]):
        if "artificial general intelligence" not in query_lower and "γενική τεχνητή νοημοσύνη" not in query_lower:
            query += " artificial general intelligence"
    if "ανάπτυξη" in problem_lower or "ανάπτυξη" in query_lower:
        if any(
            k in problem_lower
            for k in ["ai", "agent", "software", "programming", "python", "τεχνητή νοημοσύνη", "πράκτορας"]
        ):
            if "παιδ" not in problem_lower and "child" not in problem_lower and "παιδαγωγ" not in problem_lower:
                if "λογισμικού" not in query_lower and "software" not in query_lower and "προγραμματισμός" not in query_lower:
                    query += " λογισμικού προγραμματισμός"
    return query.strip()

async def vet_results(state: PipelineState, results: list[dict], services: WorkflowServices) -> None:
    services.log("VETTING", f"Applying batch CoT vetting to {len(results)} results...", state)
    snippets = []
    for i, r in enumerate(results):
        text = r.get("snippet", "")
        if text:
            snippets.append({"index": i, "url": r.get("url", ""), "text": text})

    if not snippets:
        state.context_quality = "good"
        state.vetted_context = results
        return

    try:
        raw_batch, _ = await services.call_llm(
            role="context_vetting",
            system_prompt=phases.COT_DETECTION_SYSTEM,
            user_prompt=phases.cot_detection_batch_prompt(state, snippets),
            max_tokens=1024,
            state=state,
        )
        batch_data = extract_json(raw_batch)
        flagged_items = batch_data.get("flagged", []) if isinstance(batch_data, dict) else []
        flagged_indices = set()
        for item in flagged_items:
            idx = item.get("index")
            if isinstance(idx, int) and 0 <= idx < len(results):
                results[idx]["vetting_flags"] = item.get("flags", [])
                flagged_indices.add(idx)
        if flagged_indices:
            services.log("VETTING", f"Flagged issues in {len(flagged_indices)}/{len(results)} results.", state)
    except Exception as e:
        # Fail closed: a vetter that could not answer has vetted nothing, so
        # nothing may be reported clean or "good" (SEC-9).
        degraded("search.vetting", None, exc=e, state=state, detail="results left unvetted")
        for r in results:
            r["vetting_unverified"] = True
        state.context_quality = "partial"
        state.vetted_context = results
        return

    flagged_count = sum(1 for r in results if r.get("vetting_flags"))
    total = len(results)
    if not results:
        state.context_quality = "missing"
    elif flagged_count == total and total > 0:
        state.context_quality = "contaminated"
    elif flagged_count > total // 2:
        state.context_quality = "partial"
    else:
        state.context_quality = "good"

    clean_results = [r for r in results if not r.get("vetting_flags")]
    dropped_count = total - len(clean_results)
    services.log("VETTING", f"Context vetting complete. Removed {dropped_count} flagged sources. Quality: {state.context_quality}", state)
    state.vetted_context = clean_results

