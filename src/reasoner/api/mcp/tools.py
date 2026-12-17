"""MCP tool definitions.

Each tool is a thin translation into the same application-layer calls the
HTTP agent routes make (api/routes/agent.py): idempotency via
application.services.idempotency, billing via run_metering.metered, results
via agent_results.summarise. No tool here re-implements any of that -- if a
behaviour is missing, it belongs in application/services/, not here.

No admin, key-management, billing-management, or GDPR tool is registered.
Deliberately: keep it that way. tests/test_mcp_tools.py pins the tool list.
"""

from __future__ import annotations

import re
from contextlib import contextmanager
from typing import Any

from fastapi import HTTPException
from mcp.server.mcpserver import Context
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations

from reasoner.api.mcp.context import McpAuthError, resolve_caller
from reasoner.core.logging_utils import redacted_errors

# build_mcp_server() in api/mcp/__init__.py already verifies `mcp` is
# installed before importing this module, so these top-level imports are
# safe -- and required: with `from __future__ import annotations`, every
# type hint below is a lazily-evaluated string, and MCPServer's tool
# introspection resolves it from this module's globals. A name imported
# only inside register_tools() would not be visible to that resolution.



def _refusal_text(exc: Exception) -> str:
    """The caller-readable text of a refusal; a dict detail gives its message."""
    if isinstance(exc, HTTPException):
        detail = exc.detail
        if isinstance(detail, dict):
            detail = detail.get("message") or detail.get("error") or detail
        return f"{exc.status_code}: {detail}"
    return str(exc)


@contextmanager
def _caller_refusals():
    """Re-raise a refusal meant for the caller as ToolError.

    mcp 2 passes only a ToolError's text to the client; any other exception
    becomes a bare "Error executing tool <name>", its text kept on the server.
    Auth, validation (ValueError, pydantic's included), the rate limit and the
    admission HTTPExceptions (402, 409, 429) are what the caller must read to
    act, as v1 showed them. Wrap only the steps before a run starts: an error
    from inside the pipeline is a crash, and its text stays on the server.
    """
    try:
        yield
    except (McpAuthError, ValueError, HTTPException) as exc:
        raise ToolError(_refusal_text(exc)) from exc


def _summary_to_dict(summary) -> dict[str, Any]:
    """RunSummary -> plain JSON-safe dict, matching the HTTP RunResult shape.

    Built field-by-field rather than via dataclasses.asdict(): that deep-copies
    every field, and copy.deepcopy() cannot handle the MappingProxyType
    RunSummary uses for claim_labels/total_tokens. A shallow dict()/list() is
    all a JSON-safe copy needs anyway. Mirrors api/routes/agent.py's own
    RunSummary -> RunResult conversion.
    """
    return {
        "preset": summary.preset,
        "method": summary.method,
        "errors": redacted_errors(summary.errors),
        "total_tokens": dict(summary.total_tokens),
        "total_cost_usd": summary.total_cost_usd,
        "duration_seconds": summary.duration_seconds,
        "synthesis": summary.synthesis,
        "critical_insights": list(summary.critical_insights),
        "open_questions": list(summary.open_questions),
        "claim_labels": dict(summary.claim_labels),
        "premises": list(summary.premises),
        "action_blueprint": list(summary.action_blueprint),
        "citations": list(summary.citations),
        "models_used": list(summary.models_used),
    }


async def _enforce_user_rate_limit(user, tier: str) -> None:
    """The per-user bucket the HTTP routes use; fails closed, as check_rate_limit."""
    from reasoner.api.rate_limit_deps import _get_rate_limiter_instance

    try:
        allowed, info = await _get_rate_limiter_instance().is_allowed_for_user(
            f"user:{user.id}", tier=tier
        )
    except Exception:
        allowed, info = False, {"retry_after": 60}
    if not allowed:
        retry_after = int(info.get("retry_after") or 60)
        raise ValueError(f"Rate limit exceeded; retry after {retry_after}s")


async def _admit_mcp_caller(ctx, *, preset: str):
    """Scope, rate limit, quota, credits and plan tier: the HTTP admission steps.

    MCP has no ``Request``, so it cannot use ``api/run_admission.admit_run``;
    this is that sequence for this door (docs/plans/
    audit-remediation-5-2026-10-29.md SEC-18). Each check is looked up on its
    module at call time, so tests can patch it.
    """
    from reasoner.api import credit_deps, quota_deps
    from reasoner.api.run_admission import record_key_run
    from reasoner.application.services.spend_limit_service import resolve_user_tier
    from reasoner.domain.api_keys import RUN_SCOPE

    user = await resolve_caller(ctx, scope=RUN_SCOPE)
    tier = (await resolve_user_tier(str(user.id))).value
    await _enforce_user_rate_limit(user, tier)
    await quota_deps.check_quota(user)
    await credit_deps.require_credits(user)
    await quota_deps.check_preset_access(preset, user, None)
    record_key_run(user)
    return user, tier


async def _run_and_bill(
    ctx,
    *,
    problem: str,
    preset: str,
    top_k: int,
    web_search: bool,
    source_type: str,
    client_run_id: str | None,
    interface: str,
) -> dict[str, Any]:
    """Shared body for reasoner_run and reasoner_followup's initial-turn case.

    Caller checks -> validation -> admit_mcp_run -> metered stream -> summary.
    The holding steps are run_admission's, shared with the HTTP routes.
    """
    from reasoner.api.run_admission import admit_mcp_run
    from reasoner.api.run_observability import CreditSink, PrometheusObserver
    from reasoner.api.schemas import CLIENT_RUN_ID_PATTERN, RunRequest
    from reasoner.api.streaming import run_stream_cached
    from reasoner.application.services.agent_results import summarise
    from reasoner.application.services.pipeline_service import PipelineService
    from reasoner.application.services.preset_service import PresetService
    from reasoner.application.services.run_metering import metered

    with _caller_refusals():
        # Checked before anything is reserved: RunRequest rejects a bad id too, but
        # only after credits are held and the id has been used as a reference.
        client_run_id = client_run_id or None  # "" has always meant "generate one"
        if client_run_id is not None and not re.fullmatch(CLIENT_RUN_ID_PATTERN, client_run_id):
            raise ValueError(f"client_run_id must match {CLIENT_RUN_ID_PATTERN}")

        user, tier = await _admit_mcp_caller(ctx, preset=preset)

        # Validate before anything is held: a reservation taken before a RunRequest
        # validation error was never released, so the caller lost the credits (BIL-7).
        req = RunRequest(
            problem=problem,
            preset=preset,
            top_k=top_k,
            web_search=web_search,
            source_type=source_type,
            client_run_id=client_run_id,
        )
        # The same holding sequence as the HTTP routes (audit 8 WS3-8): a refusal or
        # a cancel releases everything held so far, shielded.
        adm = await admit_mcp_run(
            user, tier=tier, problem=problem, preset=preset, client_run_id=client_run_id,
        )
    run_ctx = adm.run_context(tier=tier, interface=interface)
    stream = run_stream_cached(
        req,
        user_id=str(user.id),
        preset_service=PresetService(),
        pipeline_service=PipelineService(),
    )

    events: list[dict] = []
    phases_seen = 0
    observer = PrometheusObserver(tier=tier, preset=preset, interface=interface)
    async for chunk in metered(stream, run_ctx, CreditSink(), observer):
        if not chunk.startswith("data: "):
            continue
        import json

        try:
            event = json.loads(chunk[6:])
        except json.JSONDecodeError:
            continue
        events.append(event)
        if event.get("type") in ("phase_start", "phase_complete"):
            phases_seen += 1
            name = event.get("name") or f"phase {event.get('phase', '?')}"
            await ctx.report_progress(phases_seen, None, message=str(name))

    return _summary_to_dict(summarise(events, preset=preset))


def register_tools(mcp) -> None:
    """Attach every Reasoner tool to *mcp*. Called once, by build_mcp_server()."""

    @mcp.tool(
        annotations=ToolAnnotations(title="Run a reasoning pipeline"),
    )
    async def reasoner_run(
        problem: str,
        ctx: Context,
        preset: str = "auto-budget",
        top_k: int = 2,
        web_search: bool = False,
        source_type: str = "general",
        client_run_id: str | None = None,
    ) -> dict[str, Any]:
        """Delegate a judgement call to a panel of models from different labs.

        They generate competing answers, critique and score each other,
        stress-test the survivors, and return one synthesis in which every
        claim is labelled VERIFIED, HYPOTHESIS, or UNKNOWN. Takes 20-90
        seconds and costs real money. Use for decisions with more than one
        defensible answer; do not use for lookups, syntax, or summarisation
        -- call reasoner_gate first if you are unsure which this is.

        Args:
            problem: The decision or question, with the constraints that matter.
            preset: Preset id from reasoner_presets. Default auto-budget lets
                the router pick the method.
            top_k: How many candidate solutions survive critique.
            web_search: Force web grounding.
            source_type: Bias sources when searching: general, academic, or news.
            client_run_id: Idempotency key. Reusing one returns the original
                run's result instead of billing a second run.
        """
        return await _run_and_bill(
            ctx,
            problem=problem,
            preset=preset,
            top_k=top_k,
            web_search=web_search,
            source_type=source_type,
            client_run_id=client_run_id,
            interface="mcp",
        )

    @mcp.tool(
        annotations=ToolAnnotations(title="Continue a conversation", read_only_hint=False),
    )
    async def reasoner_followup(
        question: str,
        conversation_id: str,
        previous_synthesis: str,
        ctx: Context,
        preset: str = "auto-budget",
    ) -> dict[str, Any]:
        """Ask a follow-up question with the prior conversation as context.

        Args:
            question: The new question.
            conversation_id: The id from a prior reasoner_run's response.
            previous_synthesis: The prior turn's synthesis text, so the model
                has continuity without replaying the full transcript.
            preset: Preset id; defaults to auto-budget.
        """
        import json

        from reasoner.api.run_admission import admit_mcp_run
        from reasoner.api.run_observability import CreditSink, PrometheusObserver
        from reasoner.api.schemas import FollowupRequest
        from reasoner.api.streaming import run_followup_stream
        from reasoner.application.services.agent_results import summarise
        from reasoner.application.services.run_metering import metered

        with _caller_refusals():
            user, tier = await _admit_mcp_caller(ctx, preset=preset)

            # Validate before reserving: a rejected question used to keep its hold,
            # which nothing released (docs/plans/audit-remediation-5-2026-10-29.md
            # BIL-27; the BIL-7 fix for reasoner_run).
            req = FollowupRequest(
                question=question,
                conversation_id=conversation_id,
                previous_synthesis=previous_synthesis,
                history=[],
                preset=preset,
            )
            adm = await admit_mcp_run(
                user, tier=tier, problem=req.question, preset=preset, kind="followup",
            )
        run_ctx = adm.run_context(tier=tier, interface="mcp")
        stream = run_followup_stream(req, user_id=str(user.id))

        events: list[dict] = []
        phases_seen = 0
        observer = PrometheusObserver(tier=tier, preset=preset, interface="mcp")
        async for chunk in metered(stream, run_ctx, CreditSink(), observer):
            if not chunk.startswith("data: "):
                continue
            try:
                event = json.loads(chunk[6:])
            except json.JSONDecodeError:
                continue
            events.append(event)
            if event.get("type") in ("phase_start", "phase_complete"):
                phases_seen += 1
                await ctx.report_progress(phases_seen, None, message=str(event.get("name", "")))

        return _summary_to_dict(summarise(events, preset=preset))

    @mcp.tool(
        annotations=ToolAnnotations(title="Preview routing", read_only_hint=True),
    )
    async def reasoner_gate(
        problem: str, ctx: Context, preset: str = "auto-budget"
    ) -> dict[str, Any]:
        """Preview how a problem would be routed, without running the pipeline.

        Returns action (direct/web_search/pipeline), method, confidence, and
        alternatives. Call this first when unsure whether reasoner_run is
        warranted -- it shares HyperGate's own cache, so a following
        reasoner_run on the same problem does not re-pay the routing cost.

        Authenticated like reasoner_run: HyperGate is five concurrent LLM
        calls, so this spends real provider budget even though it runs no
        pipeline. reasoner_estimate and reasoner_presets stay open because
        they spend nothing.
        """
        from reasoner.api.schemas import RunRequest
        from reasoner.application.services.gate_service import decide_route
        from reasoner.application.services.spend_limit_service import resolve_user_tier

        with _caller_refusals():
            # Same length cap and prompt sanitizers as POST /api/gate, checked before
            # any allowance is spent; the raw text otherwise reached HyperGate's prompts.
            req = RunRequest(problem=problem, preset=preset)
            user = await resolve_caller(ctx)
            # Five LLM calls per new problem with no limit made this an open spend
            # tap for any key holder. Same per-user bucket as the HTTP routes (BIL-7).
            tier = (await resolve_user_tier(str(user.id))).value
            await _enforce_user_rate_limit(user, tier)
            from reasoner.api.run_admission import within_gate_allowance

            if not await within_gate_allowance(str(user.id)):
                raise ValueError(
                    "Daily free routing-preview allowance used; retry after UTC midnight"
                )
        return await decide_route(req.problem, req.preset)

    @mcp.tool(
        annotations=ToolAnnotations(title="Estimate cost", read_only_hint=True),
    )
    async def reasoner_estimate(problem: str, preset: str = "auto-budget") -> dict[str, Any]:
        """Estimate tokens, USD cost, and duration for a problem and preset.

        Does not run anything. Use to stay inside a budget before calling
        reasoner_run.
        """
        from reasoner.application.services.estimate_service import estimate_cost

        with _caller_refusals():
            return await estimate_cost(problem, preset)

    @mcp.tool(
        annotations=ToolAnnotations(title="List presets", read_only_hint=True),
    )
    async def reasoner_presets() -> dict[str, Any]:
        """List available presets with method, description, and primary model.

        Fetch once and cache; preset ids are data, not constants -- the
        catalogue changes independently of this tool's schema.
        """
        from reasoner.presets import PRESETS

        return {
            "presets": {
                preset_id: {
                    "name": preset.name,
                    "description": preset.description,
                    "primary_id": preset.primary_id,
                }
                for preset_id, preset in PRESETS.items()
            }
        }

    @mcp.tool(
        annotations=ToolAnnotations(title="Health check", read_only_hint=True),
    )
    async def reasoner_health() -> dict[str, Any]:
        """Check that Reasoner is reachable and its dependencies are healthy.

        Public-detail view (no pool sizes, no Python version) -- same as an
        unauthenticated GET /api/health.
        """
        from reasoner.application.services.health_service import check_health

        return await check_health(is_admin=False)


__all__ = ["register_tools"]
