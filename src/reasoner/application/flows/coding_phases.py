"""Coding phase logic."""

from __future__ import annotations

import asyncio
import logging
from typing import Any

import reasoner.phases as phases
from reasoner.application.flows.base import WorkflowServices, require_survivors
from reasoner.core.constants_limits import MAX_CODING_FILES
from reasoner.core.degrade import degraded
from reasoner.core.exceptions import PhaseError
from reasoner.domain.core_types import SolutionCandidate
from reasoner.domain.pipeline_state import PipelineState
from reasoner.infrastructure.search.discovery import get_search_client_for_method
from reasoner.models import PerspectiveType
from reasoner.parsing import coerce_list, coerce_records, coerce_text, extract_json

logger = logging.getLogger(__name__)


async def run_coding_library_search_phase(state: PipelineState, services: WorkflowServices) -> None:
    """Search for library docs, API references, and existing solutions."""
    services.log("CODING", "Searching for library docs and API references...", state)
    try:
        from reasoner.presets import get_preset_price_tier
        tier = get_preset_price_tier(state.preset_name) or "budget"
        client, _ = await get_search_client_for_method("research", tier, source_type="code")

        # Extract technology keywords from the problem
        raw_plan, _ = await services.call_llm(
            role="primary",
            system_prompt=phases.ARTICLE_RETRIEVAL_PLAN_SYSTEM,
            user_prompt=phases.article_retrieval_plan_prompt(state),
            state=state
        )
        plan = extract_json(raw_plan)
        queries = coerce_list(plan.get("queries"))[:3]

        import asyncio as _asyncio
        async def _search(q):
            try: return await client.search(q, num_results=5)
            except Exception as exc:
                return degraded("coding.library_search", [], exc=exc, state=state)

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

        state.web_discovery_results = flattened[:10]
        if flattened:
            services.log("CODING", f"Found {len(flattened)} relevant references.", state)
    except Exception as e:
        services.log("CODING", f"Library search failed: {e}", state)
        degraded(
            "coding.library_phase", None, exc=e, state=state,
            detail="no web sources found",
        )


async def run_coding_cve_search_phase(state: PipelineState, services: WorkflowServices) -> None:
    """Search for known vulnerabilities and security patterns for the technology stack."""
    services.log("CODING", "Searching for known vulnerabilities and security patterns...", state)
    try:
        # Extract the spec's language/framework to target CVE search
        spec = state.coding_state.get("spec", {})
        lang = spec.get("language", "")
        framework = spec.get("framework", "")

        queries = [f"{lang} {framework} security vulnerabilities CVE"]
        if framework:
            queries.append(f"{framework} OWASP security best practices")
        queries.append(f"{lang} secure coding guidelines")

        from reasoner.presets import get_preset_price_tier
        tier = get_preset_price_tier(state.preset_name) or "budget"
        client, _ = await get_search_client_for_method("research", tier, source_type="general")

        import asyncio as _asyncio
        async def _search(q):
            try: return await client.search(q, num_results=5)
            except Exception as exc:
                return degraded("coding.cve_search", [], exc=exc, state=state)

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

        state.coding_state["cve_search_results"] = flattened[:10]
        if flattened:
            services.log("CODING", f"Found {len(flattened)} security references.", state)
    except Exception as e:
        services.log("CODING", f"CVE search failed: {e}", state)
        degraded(
            "coding.cve_phase", None, exc=e, state=state,
            detail="no web sources found",
        )


def _safe_extract_json(
    raw: str,
    services: WorkflowServices,
    state: PipelineState,
    phase: str,
    fallback: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Parse JSON from an LLM response, degrading gracefully on failure.

    Budget (and even premium) models often return raw code or markdown instead
    of the requested JSON structure. Rather than crashing the whole pipeline on
    a ParseError, log the failure and return a fallback that preserves the raw
    text so downstream phases can still surface the model's output.
    """
    try:
        return extract_json(raw)
    except Exception as exc:
        services.log("CODING", f"{phase}: JSON parse failed ({exc}); using raw fallback", state)
        degraded(f"coding.{phase}_parse", None, exc=exc, state=state)
        result = dict(fallback) if fallback else {}
        result.setdefault("raw", raw)
        return result

async def run_coding_spec_phase(state: PipelineState, services: WorkflowServices) -> None:
    services.log("CODING", "Analyzing coding request and producing spec...", state)
    raw, _ = await services.call_llm(
        role="coding_spec",
        system_prompt=phases.CODING_SPEC_SYSTEM,
        user_prompt=phases.coding_spec_prompt(state),
        state=state,
    )
    data = _safe_extract_json(raw, services, state, "spec")
    state.coding_state["spec"] = data
    state.coding_state["language"] = coerce_text(data.get("language"))
    state.coding_state["framework"] = coerce_text(data.get("framework"))

    # A model may list a file as a bare path string, or name the path "file"
    # or "name"; every reader expects a dict with "path". One with no path at
    # all is dropped: generate would raise KeyError on it.
    files = []
    for f in coerce_list(data.get("files")):
        spec = f if isinstance(f, dict) else {"path": str(f)} if f else {}
        path = spec.get("path") or spec.get("file") or spec.get("filename") or spec.get("name")
        if path:
            entry = {**spec, "path": str(path)}
            # "dependencies": null would crash every later prompt that joins them
            # (audit 4, finding 17); normalise once, where the spec is stored.
            for key in ("dependencies", "public_interface", "key_decisions"):
                if key in entry:
                    entry[key] = [str(x) for x in coerce_list(entry[key])]
            files.append(entry)
    if not files:
        # Spec parse failed or returned no files. Synthesize a single default
        # file spec so the generate phase can still produce code from the request.
        services.log("CODING", "spec produced no files; using single-file fallback spec", state)
        # The generate prompt carries the whole request in its user-input
        # fence; a copy here would repeat it inside the spec's external fence.
        files = [{"path": "solution.py", "purpose": "Implement the request above in full."}]
    state.coding_state["files_to_generate"] = files

async def run_coding_generate_phase(state: PipelineState, services: WorkflowServices) -> None:
    services.log("CODING", "Generating production code files in parallel...", state)
    files_to_generate: list[dict[str, Any]] = state.coding_state.get("files_to_generate", [])
    if not files_to_generate:
        state.errors.append("CODING: No files in spec — cannot generate.")
        return
    if len(files_to_generate) > MAX_CODING_FILES:
        msg = f"Spec lists {len(files_to_generate)} files; generating the first {MAX_CODING_FILES}."
        services.log("CODING", msg, state)
        files_to_generate = files_to_generate[:MAX_CODING_FILES]

    # Cap concurrent LLM calls to avoid rate-limit exhaustion on premium models.
    # 14 simultaneous calls to claude-sonnet reliably triggers 429s; 4 is safe.
    _sem = asyncio.Semaphore(4)

    async def _generate_one(file_spec: dict[str, Any]) -> dict[str, Any]:
        async with _sem:
            raw, _ = await services.call_llm(
                role="coding_generate",
                system_prompt=phases.CODING_GENERATE_SYSTEM,
                user_prompt=phases.coding_generate_prompt(state, file_spec),
                state=state,
            )
        result = _safe_extract_json(raw, services, state, "generate", fallback={"path": file_spec.get("path")})
        # Always enforce the expected path — never let the model override it.
        result["path"] = file_spec.get("path", result.get("path", "unknown"))
        if not result.get("content"):
            # On JSON-parse failure the raw model output is preserved under "raw";
            # use it as the file content rather than discarding the generated code.
            # With neither, the file failed: a placeholder here shipped as code
            # (method audit 4, finding 10); gather() records the raised error.
            if not result.get("raw"):
                raise PhaseError(
                    f"no content for {result['path']}", phase=3, phase_name="Code Generation"
                )
            result["content"] = result["raw"]
        # A dict or number "content" crashed the review prompt's slice.
        result["content"] = str(result["content"])
        result["key_decisions"] = [str(x) for x in coerce_list(result.get("key_decisions"))]

        # Strip verbalized-sampling <think> tags from generated code
        if "<think>" in str(result.get("content", "")):
            from reasoner.core.parsing import strip_reasoning_tags
            result["content"] = strip_reasoning_tags(result["content"])
        return result

    results = await asyncio.gather(*[_generate_one(f) for f in files_to_generate], return_exceptions=True)

    generated: list[dict[str, Any]] = []
    failures: list[str] = []
    causes: list[BaseException] = []
    for i, res in enumerate(results):
        if isinstance(res, Exception):
            causes.append(res)
            # A failed file is reported, not stored: "# Error: ..." content was
            # reviewed and shipped as if it were code (FLOW-10).
            path = files_to_generate[i].get("path", f"file_{i}")
            msg = f"CODING: generating {path} failed: {res}"
            state.errors.append(msg)
            failures.append(msg)
        else:
            generated.append(res)
    require_survivors(
        generated, failures, phase=3, phase_name="Code Generation", causes=causes
    )

    state.coding_state["generated_files"] = generated

async def run_coding_review_phase(state: PipelineState, services: WorkflowServices) -> None:
    services.log("CODING", "Running adversarial security and quality review...", state)
    if not state.coding_state.get("generated_files"):
        state.errors.append("CODING: No generated files to review.")
        return

    raw, _ = await services.call_llm(
        role="coding_review",
        system_prompt=phases.CODING_REVIEW_SYSTEM,
        user_prompt=phases.coding_review_prompt(state),
        state=state,
    )
    data = _safe_extract_json(raw, services, state, "review")
    # Issues arrive as null or as bare strings; every reader wants dicts
    # (audit 4, finding 17).
    for key in ("critical_issues", "high_issues"):
        if key in data:
            data[key] = [
                i if isinstance(i, dict) else {"issue": str(i)}
                for i in coerce_list(data[key]) if i
            ]
    state.coding_state["review"] = data

async def run_coding_tests_phase(state: PipelineState, services: WorkflowServices) -> None:
    services.log("CODING", "Generating test suite...", state)
    raw, _ = await services.call_llm(
        role="coding_tests",
        system_prompt=phases.CODING_TESTS_SYSTEM,
        user_prompt=phases.coding_tests_prompt(state),
        state=state,
    )
    data = _safe_extract_json(raw, services, state, "tests")
    # The serializer and the assemble prompt read each file by its path.
    if "test_files" in data:
        data["test_files"] = [
            tf for tf in coerce_records(data["test_files"], "path") if tf["path"]
        ]
    state.coding_state["tests"] = data

async def run_coding_assemble_phase(state: PipelineState, services: WorkflowServices) -> None:
    services.log("CODING", "Assembling final production-ready output...", state)
    data: dict = {}
    try:
        raw, _ = await services.call_llm(
            role="coding_assemble",
            system_prompt=phases.CODING_ASSEMBLE_SYSTEM,
            user_prompt=phases.coding_assemble_prompt(state),
            state=state,
        )
        data = _safe_extract_json(raw, services, state, "assemble")
    except Exception as exc:
        # Assemble is an enhancement pass; when the consolidated prompt is too large
        # or the LLM times out, fall back to the already-generated files directly.
        services.log("CODING", f"assemble LLM call failed ({exc}); using generated files as-is", state)
        degraded("coding.assemble", None, exc=exc, state=state, detail="no README was written")
    # The generated files are delivered as they are. Assemble is shown only
    # their names and sizes, so any "files" in its reply would be code written
    # blind; it is ignored, and review issues stay open, listed below.
    # The test files are part of the delivery; they used to be shown only as
    # paths and "covers" lines, without their code.
    tests = state.coding_state.get("tests") or {}
    test_files = [
        {"path": tf["path"], "content": tf["content"]}
        for tf in (tests.get("test_files") or [])
        if isinstance(tf, dict) and tf.get("path") and isinstance(tf.get("content"), str)
    ]
    state.coding_state["final_files"] = state.coding_state.get("generated_files", []) + test_files
    state.coding_state["readme"] = coerce_text(data.get("readme"))
    state.coding_state["fixes_applied"] = []
    review = state.coding_state.get("review") or {}
    open_issues = [
        f"Unfixed {level} review issue [{i.get('file', '?')}]: {i.get('issue', '')}"
        for level, key in (("critical", "critical_issues"), ("high", "high_issues"))
        for i in (review.get(key) or []) if isinstance(i, dict)
    ]
    limitations = data.get("known_limitations") or []
    state.coding_state["known_limitations"] = (
        list(limitations) if isinstance(limitations, list) else [str(limitations)]
    ) + open_issues

    readme = state.coding_state.get("readme", "")
    # Add a compact file index to candidates — NOT full file content.
    # Full file content can be thousands of tokens per file; including it
    # verbatim would cause the downstream synthesis phase to overflow the
    # context window (1M for claude-sonnet-5). The actual files are
    # stored in coding_state["final_files"] and don't need to be duplicated.
    files_index = "\n".join(
        f"- {f.get('path', '?')} ({len(f.get('content', '').splitlines())} lines)"
        for f in state.coding_state.get("final_files", [])
    )
    full_output = (
        f"{readme}\n\n## Generated Files\n{files_index}"
        if readme else f"## Generated Files\n{files_index}"
    ).strip()

    state.candidates.append(
        SolutionCandidate(
            perspective=PerspectiveType.CONSTRUCTIVE,
            content=full_output,
            key_insights=[],
            model_used="",
        )
    )

    # Populate final_solution so the pipeline state is complete even without
    # a downstream synthesis phase (coding skips synthesis — see coding.py).
    from reasoner.domain.core_types import FinalSolution, MetaCognitiveAudit
    state.final_solution = FinalSolution(
        core_solution=full_output,
        critical_insights=[],
        action_blueprint=[],
        open_questions=state.coding_state["known_limitations"],
        claim_labels={},
        meta_audit=MetaCognitiveAudit(
            most_dangerous_assumption="",
            dominant_bias="",
            remaining_uncertainty="",
            assumption_failure_impact="",
            non_obvious_insight="",
        ),
        sources=[],
        layout_hints={"type": "code"},
    )
