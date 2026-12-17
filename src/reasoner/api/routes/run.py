"""Run, follow-up, search, cache and stop routes.

Moved verbatim out of ``api/__init__.py`` (audit 8 WS12-14). ``stop_run`` is
shared with the WebSocket stop message (routes/websocket.py).
"""

from __future__ import annotations

import logging

from fastapi import APIRouter, Depends, Header, HTTPException, Request

from reasoner.api import components
from reasoner.api.auth_deps import require_csrf
from reasoner.api.cache import clear_disk_cache, clear_memory_cache
from reasoner.api.credit_deps import require_credits_if_authenticated
from reasoner.api.dependencies import (
    get_optional_user,
    get_pipeline_service,
    get_preset_service,
    get_search_service,
    run_tier_label,
)
from reasoner.api.quota_deps import check_quota_if_authenticated
from reasoner.api.rate_limit_deps import check_rate_limit
from reasoner.api.run_admission import (
    Admission,
    MeteredSSEResponse,
    admit_flat_charge,
    admit_run,
    close_flat_charge,
)
from reasoner.api.schemas import (
    FollowupRequest,
    RunRequest,
    SearchRequest,
)
from reasoner.api.stop_token import is_anonymous_owner, stop_token_matches
from reasoner.api.streaming import (
    run_followup_stream,
    run_stream_cached,
)
from reasoner.application.services.pipeline_service import PipelineService
from reasoner.application.services.preset_service import PresetService
from reasoner.application.services.search_service import SearchService
from reasoner.core.settings import settings
from reasoner.domain.saas import QuotaResult, User
from reasoner.infrastructure.redis.run_state import _run_state_manager as _run_store

logger = logging.getLogger(__name__)

router = APIRouter()


async def _run_stream_with_metrics(
    req: RunRequest,
    request: Request,
    user: User | None,
    preset_service: PresetService,
    pipeline_service: PipelineService,
    *,
    adm: Admission,
):
    """Stream a run through the shared metering wrapper.

    Settlement, disconnect handling, and metrics all live in
    ``application/services/run_metering.py`` so the sync endpoint and the MCP
    adapter bill a run exactly the way this one does.

    ``reference_id``/``reserved_credits`` come from the caller, which already
    reserved this run's estimated cost (``reserve_run_budget``, called before
    ``StreamingResponse`` is constructed so an ``InsufficientCreditsError``
    can still become a clean 402 -- a generator body is too late for that,
    the response has already started).
    """
    from reasoner.logging_utils import set_log_context

    tier = await run_tier_label(user, request)
    preset = adm.preset
    set_log_context(user_id=str(user.id) if user else None, tier=tier, preset=preset)

    # Metrics are optional — degrade gracefully if QueryTimer is missing
    timer = None
    try:
        from reasoner.api.metrics import QueryTimer
        timer = QueryTimer(preset=preset)
        timer.start()
    except (ImportError, AttributeError):
        pass

    from reasoner.api.run_observability import CreditSink, PrometheusObserver
    from reasoner.application.services.run_metering import metered

    user_id = str(user.id) if user else None
    # From the admission, so metered() also gets the run_claim and quota_slot:
    # without them a failed run kept its client_run_id (retry 409) and a free
    # run kept its quota slot.
    ctx = adm.run_context(tier=tier, interface="web")
    stream = run_stream_cached(
        req,
        request=request,
        user_id=user_id,
        preset_service=preset_service,
        pipeline_service=pipeline_service,
    )
    async for chunk in metered(
        stream,
        ctx,
        CreditSink(),
        PrometheusObserver(tier=tier, preset=preset, interface="web", timer=timer),
    ):
        yield chunk


async def _run_followup_stream_with_metrics(
    req: FollowupRequest,
    request: Request,
    user: User | None,
    *,
    adm: Admission,
):
    """Stream a follow-up run through the shared metering wrapper.

    A follow-up costs real LLM spend, and the caller has already *debited* the
    estimate against the user's balance before this generator starts. Only
    ``metered()``'s finally -> _true_up -> sink.release gives that hold back and
    settles the run's actual cost, so streaming the raw generator (as this
    endpoint did) charged every follow-up turn the full worst-case estimate,
    permanently, and never billed what the run really used. Mirrors
    _run_stream_with_metrics above -- the reservation and the settlement must
    share one reference_id.
    """
    from reasoner.api.run_observability import CreditSink, PrometheusObserver
    from reasoner.application.services.run_metering import metered
    from reasoner.logging_utils import set_log_context

    tier = await run_tier_label(user, request)
    preset = adm.preset
    user_id = str(user.id) if user else None
    set_log_context(user_id=user_id, tier=tier, preset=preset)

    timer = None
    try:
        from reasoner.api.metrics import QueryTimer
        timer = QueryTimer(preset=preset)
        timer.start()
    except (ImportError, AttributeError):
        pass

    ctx = adm.run_context(tier=tier, interface="web")
    stream = run_followup_stream(req, request=request, user_id=user_id)
    async for chunk in metered(
        stream,
        ctx,
        CreditSink(),
        PrometheusObserver(tier=tier, preset=preset, interface="web", timer=timer),
    ):
        yield chunk


# ── Main pipeline endpoint ───────────────────────────────────────


@router.post("/api/run")
async def run_pipeline(
    request: Request,
    req: RunRequest,
    user: User | None = Depends(get_optional_user),
    rate_limit_checked = Depends(check_rate_limit),
    quota: QuotaResult | None = Depends(check_quota_if_authenticated),
    credits_checked = Depends(require_credits_if_authenticated),
    csrf_checked = Depends(require_csrf),
    preset_service: PresetService = Depends(get_preset_service),
    pipeline_service: PipelineService = Depends(get_pipeline_service),
):
    """
    Run pipeline with optional authentication and rate limiting.

    Authenticated users get higher rate limits and priority processing.
    """
    preset = req.preset or "auto-budget"
    adm = await admit_run(
        request, user=user, problem=req.problem, preset=preset, client_run_id=req.client_run_id,
    )
    return MeteredSSEResponse(
        _run_stream_with_metrics(
            req, request, user, preset_service, pipeline_service, adm=adm,
        ),
        adm,
        headers={
            "X-RateLimit-Limit": str(request.state.rate_limit_info.get("limit_minute")),
            "X-RateLimit-Remaining": str(request.state.rate_limit_info.get("remaining_minute")),
        },
    )


@router.post("/api/run-followup")
async def run_followup_pipeline(
    request: Request,
    req: FollowupRequest,
    user: User | None = Depends(get_optional_user),
    rate_limit_checked = Depends(check_rate_limit),
    quota: QuotaResult | None = Depends(check_quota_if_authenticated),
    credits_checked = Depends(require_credits_if_authenticated),
    csrf_checked = Depends(require_csrf),
):
    """
    Run the Reasoner pipeline for a follow-up question with full conversation context.

    Carries the same gates as ``/api/run``: a follow-up runs the identical
    pipeline at identical cost, so quota, credits, and the anonymous trial cap
    all have to apply here too. Without them an anonymous caller could hand-build
    a conversation payload and run unbounded premium pipelines on the operator's
    provider keys behind nothing but the per-IP rate limiter.
    """
    preset = req.preset or "auto-budget"
    adm = await admit_run(
        request, user=user, problem=req.question, preset=preset,
        client_run_id=req.client_run_id, kind="followup",
    )
    return MeteredSSEResponse(
        _run_followup_stream_with_metrics(
            req, request, user, adm=adm,
        ),
        adm,
        headers={
            "X-RateLimit-Limit": str(request.state.rate_limit_info.get("limit_minute")),
            "X-RateLimit-Remaining": str(request.state.rate_limit_info.get("remaining_minute")),
        },
    )


@router.post("/api/search")
async def search_web(
    req: SearchRequest,
    request: Request,
    user: User | None = Depends(get_optional_user),
    rate_limit_checked = Depends(check_rate_limit),
    search_service: SearchService = Depends(get_search_service),
):
    """
    Advanced web search via multi-backend search pipeline.
    Returns raw discovery results. When smart=True, the query is decomposed
    into focused sub-queries via a lightweight LLM, searched in parallel,
    deduplicated, and grouped.

    Charged flat (BIL-26): every call spends on a paid search provider.
    """
    from reasoner.core.constants_limits import (
        SEARCH_ESTIMATED_COST_USD,
        SMART_SEARCH_ESTIMATED_COST_USD,
    )

    charge = await admit_flat_charge(
        request,
        user=user,
        cost_usd=SMART_SEARCH_ESTIMATED_COST_USD if req.smart else SEARCH_ESTIMATED_COST_USD,
        kind="smart-search" if req.smart else "search",
    )
    served = False
    try:
        from reasoner.infrastructure.search.discovery import smart_search

        if req.smart:
            results = await smart_search(
                req.query,
                source_type=req.source_type,
                num_results=req.num_results,
            )
        else:
            results = await search_service.search(
                req.query,
                source_type=req.source_type,
                num_results=req.num_results,
            )
        served = True
        return {
            "query": req.query,
            "source_type": req.source_type,
            "results": results,
        }
    except Exception as exc:
        logger.warning(f"Web search failed: {exc}")
        # The provider's error text can name hosts, keys' owners or quotas: keep it in the log.
        raise HTTPException(status_code=503, detail="Search is temporarily unavailable") from exc
    finally:
        await close_flat_charge(charge, served=served)


@router.delete("/api/cache", dependencies=[Depends(check_rate_limit)])
async def clear_cache(
    request: Request,
    csrf_checked = Depends(require_csrf),
):
    # Cache deletion is destructive and global -- require the admin key in
    # every environment, not just production (security-remediation-plan.md
    # Phase 5 item 2: this used to be wide open outside production). An
    # operator without ADMIN_API_KEY configured at all (fresh local dev)
    # keeps today's frictionless behavior; anyone who HAS set the key must
    # present it, in every environment.
    #
    # `request: Request` must stay a required, non-Optional param — FastAPI
    # injects it via special-casing on the bare type; `Request | None = None`
    # breaks that special-casing and raises FastAPIError at route
    # registration (Request is not a valid Pydantic field type), which took
    # the whole app down at import time.
    from reasoner.api.admin_auth import verify_admin_key

    if settings.ADMIN_API_KEY and not verify_admin_key(request.headers.get("X-Admin-Key")):
        raise HTTPException(status_code=403, detail="Admin access required")
    cleared = clear_disk_cache()
    clear_memory_cache()
    logger.warning(
        "Cache invalidated: %d entries cleared (admin_key_configured=%s)",
        cleared,
        bool(settings.ADMIN_API_KEY),
    )
    return {"cleared": cleared}


@router.post("/api/stop")
async def stop_pipeline(
    run_id: str | None = None,
    user: User | None = Depends(get_optional_user),
    rate_limit_checked = Depends(check_rate_limit),
    csrf_checked = Depends(require_csrf),
    x_stop_token: str | None = Header(
        None,
        alias="X-Stop-Token",
        description="An anonymous run's stop token: the `stop_token` field of the "
        "`connecting` frame on that run's own SSE stream.",
    ),
):
    """Cancel a running pipeline.

    Authenticated users can only cancel their own runs. An anonymous run needs
    the stop token its stream sent: the ``connecting`` frame of ``POST /api/run``
    carries ``stop_token`` for an anonymous caller only, and this endpoint takes
    it in the ``X-Stop-Token`` header. Global stop (no run_id) requires admin scope.
    """
    # Detect whether we're in a real FastAPI call or a direct function call.
    # In direct calls, Depends() objects are passed through instead of resolved.
    is_authenticated = isinstance(user, User)

    # If a specific run_id is provided, cancel only that run.
    if run_id:
        # lookup() also sees runs on other workers (via Redis).
        active, run_owner = await _run_store.lookup(run_id)
        if not active:
            return {"status": "not found", "cancelled": []}
        is_admin = "admin" in (getattr(user, "scopes", None) or [])
        if not run_owner or is_anonymous_owner(run_owner):
            # An anonymous run is stopped with the token its stream gave the caller:
            # its id is not a secret. A run with no owner at all (registered before
            # tokens existed) has no token, so only an admin can stop it here; its
            # own caller still stops it by closing the stream.
            token = x_stop_token if isinstance(x_stop_token, str) else None
            if not is_admin and not stop_token_matches(run_owner or "", token):
                raise HTTPException(
                    status_code=403,
                    detail="Cannot cancel this run: send the stop token its stream gave you",
                )
        elif (not is_authenticated or str(user.id) != run_owner) and not is_admin:
            raise HTTPException(
                status_code=403,
                detail="Cannot cancel another user's run",
            )
        targets = [run_id]
    else:
        # Global stop: admin only
        if not is_authenticated:
            raise HTTPException(
                status_code=401,
                detail="Authentication required for global stop",
            )
        # Check admin scope
        user_scopes = getattr(user, "scopes", None) or []
        if "admin" not in user_scopes:
            raise HTTPException(
                status_code=403,
                detail="Admin scope required for global stop",
            )
        targets = await _run_store.request_cancel_all()
        for rid in targets:  # already cancelled; this records user_stopped
            try:
                await stop_run(rid, reason="admin global stop")
            except Exception:
                # Every run is cancelled already: one failure must not 500 the
                # request or skip the remaining runs' events.
                logger.warning("global stop: run %s not recorded", rid, exc_info=True)
        return {"status": "stop requested", "cancelled": targets}

    for rid in targets:
        await stop_run(rid)

    return {"status": "stop requested", "cancelled": targets}


async def stop_run(run_id: str, reason: str = "user_requested") -> None:
    """Stop one run through StopPipelineCommand, which records `user_stopped`.

    Shared by /api/stop and the WebSocket stop message; each checks ownership
    first. Before audit 8 WS1-9 both cancelled the run store directly, so the
    handler, and the event it records, never ran on the real path.
    """
    import time
    import uuid

    from reasoner.application.commands import StopPipelineCommand

    # Cancel before building the registry: get_architecture_components() is
    # synchronous and builds providers on first use, and cancelling a billed
    # run matters more than the event. The handler's own cancel is idempotent.
    await _run_store.request_cancel(run_id)
    try:
        _, registry = components.get_architecture_components()
    except Exception:
        logger.warning("stop_run: no handler registry, user_stopped not recorded", exc_info=True)
        return
    await registry.handle_command(StopPipelineCommand(
        command_id=str(uuid.uuid4()), timestamp=time.time(),
        pipeline_id=run_id, reason=reason,
    ))
