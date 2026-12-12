"""Research phase logic."""

from __future__ import annotations

import asyncio
import logging

import reasoner.phases as phases
from reasoner.application.flows.base import WorkflowServices
from reasoner.application.flows.search_phases import vet_results
from reasoner.core.constants import TRUNCATION
from reasoner.core.settings import settings
from reasoner.domain.pipeline_state import PipelineState
from reasoner.infrastructure.search.discovery import get_search_client_for_method
from reasoner.parsing import ParseError, extract_json

logger = logging.getLogger(__name__)

async def run_research_web_search_phase(
    state: PipelineState,
    services: WorkflowServices,
    domain: str | None = None
) -> None:
    # Prism classifier (optional enrichment)
    if settings.PRISM_CLASSIFIER_ENABLED:
        from reasoner.application.services.prism_classifier import classify_query
        classification = await classify_query(state.problem, services, state)
        state.method_state.set("prism", {
            **state.method_state.get("prism"),
            "classification": {
                "skip_search": classification.skip_search,
                "personal_search": classification.personal_search,
                "academic_search": classification.academic_search,
                "discussion_search": classification.discussion_search,
                "show_weather_widget": classification.show_weather_widget,
                "show_stock_widget": classification.show_stock_widget,
                "show_calculation_widget": classification.show_calculation_widget,
                "standalone_follow_up": classification.standalone_follow_up,
            },
        })

    if settings.PRISM_RESEARCHER_ENABLED:
        from reasoner.application.flows.prism_research import run_prism_research_phase
        from reasoner.presets import get_preset_price_tier
        tier = get_preset_price_tier(state.preset_name) or "budget"
        client, _ = await get_search_client_for_method("prism", tier)
        file_search = None
        if settings.PRISM_FILE_SEARCH_ENABLED:
            from reasoner.documents.vector_store import DocumentVectorStore
            file_search = DocumentVectorStore()
        # "balanced" (6 iterations), not "quality" (25): this runs inside the
        # phase's timeout, and 25 iterations cannot finish in it (FLOW-9).
        await run_prism_research_phase(
            state, services, client, mode="balanced", file_search=file_search
        )
        # Backfill remainder.web_discovery_results from citations for downstream
        # phases that still consume vetted_context
        prism = state.method_state.get("prism")
        state.remainder.web_discovery_results = [
            {"url": c["url"], "title": c["title"], "snippet": c["snippet"]}
            for c in prism.get("citations", [])
        ]
        return

    services.log("RESEARCH", "Starting deep iterative research...", state)
    max_iterations = 3
    current_knowledge = []

    try:
        from reasoner.presets import get_preset_price_tier
        tier = get_preset_price_tier(state.preset_name) or "budget"
        client, _ = await get_search_client_for_method("research", tier)
    except Exception as e:
        services.log("RESEARCH", f"Failed to initialize discovery client: {e}", state)
        state.errors.append(f"Research: Client init failed: {e}")
        return

    for i in range(1, max_iterations + 1):
        services.log("RESEARCH", f"Iteration {i}/{max_iterations}: Planning searches...", state)
        raw, _ = await services.call_llm(
            role="primary",
            phase_key="research",
            system_prompt=phases.DEEP_RESEARCH_SYSTEM,
            user_prompt=phases.deep_research_prompt(state, current_knowledge, i, max_iterations),
            state=state
        )
        try:
            data = extract_json(raw)
        except ParseError as e:
            services.log("RESEARCH", f"Failed to parse research plan: {e}", state)
            break

        action = data.get("action")
        reasoning = data.get("reasoning", "")
        services.log("RESEARCH", f"Action: {action}. Reason: {reasoning}", state)

        # No i == max_iterations stop here: a plan call is paid for, so its
        # searches run. The loop's range ends research without a plan nobody uses.
        if action == "done":
            break

        _raw_q = data.get("queries", [])
        if isinstance(_raw_q, list):
            queries = _raw_q[:TRUNCATION.KEY_INSIGHTS]
        elif isinstance(_raw_q, str) and _raw_q.strip():
            queries = [_raw_q.strip()]
        else:
            queries = []
        if not queries:
            break

        services.log("RESEARCH", f"Executing queries: {queries}", state)

        # Enforce domain if provided
        async def _search(q):
            try:
                return await client.search(q, num_results=3, domain=domain)
            except Exception as exc:
                services.log("RESEARCH", f"Query failed '{q}': {exc}", state)
                return []

        results_nested = await asyncio.gather(*[_search(q) for q in queries], return_exceptions=True)
        results_nested = [r for r in results_nested if not isinstance(r, Exception)]

        # Flatten and deduplicate
        new_results = []
        seen_urls = {res.get("url") for res in current_knowledge}

        for res_list in results_nested:
            for res in (res_list or []):
                url = res.get("url")
                if url and url not in seen_urls:
                    seen_urls.add(url)
                    new_results.append(res)

        services.log("RESEARCH", f"Found {len(new_results)} new unique sources.", state)
        current_knowledge.extend(new_results)

    if current_knowledge:
        # Vetted as in multi_perspective and debate: synthesis reads these as sources.
        await vet_results(state, current_knowledge, services)
        current_knowledge = list(state.vetted_context)
    state.web_discovery_results = current_knowledge
    services.log("RESEARCH", f"Deep research complete. Total sources: {len(state.web_discovery_results)}", state)
    if not current_knowledge:
        # Synthesis then says so (synthesis_prompt) instead of citing nothing silently.
        state.errors.append("Research: no web sources found; the answer is not web-grounded.")
