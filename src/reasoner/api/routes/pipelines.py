"""Event store and pipeline management endpoints."""

from __future__ import annotations

import logging
import time

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import ValidationError

from reasoner.api import components
from reasoner.api.auth_deps import require_csrf
from reasoner.api.credit_deps import require_credits_if_authenticated
from reasoner.api.dependencies import (
    get_current_user,
    require_admin_scope,
    require_key_scope,
    run_tier_label,
)
from reasoner.api.quota_deps import check_quota_if_authenticated
from reasoner.api.rate_limit_deps import check_rate_limit
from reasoner.api.run_admission import MeteredSSEResponse, admit_run
from reasoner.api.run_observability import CreditSink, PrometheusObserver
from reasoner.application.queries import GetPipelineStatusQuery
from reasoner.application.services.run_metering import metered
from reasoner.core.settings import settings
from reasoner.domain.api_keys import RUN_SCOPE
from reasoner.domain.auth import Scope
from reasoner.domain.saas import User
from reasoner.infrastructure.redis.run_state import _run_state_manager as _run_store

logger = logging.getLogger(__name__)
# On the router, so a new route cannot forget it. FastAPI resolves it once per
# request, so resume-stream, which also names it, is not counted twice.
router = APIRouter(dependencies=[Depends(check_rate_limit)])


async def _refuse_if_running(pipeline_id: str) -> None:
    """409 while a run with this id is live on any worker.

    A resume would re-register the same run id (overwriting its cancel event,
    and the first teardown would leave the other unstoppable); a delete would
    erase rows the live run then writes back.
    """
    active, _ = await _run_store.lookup(pipeline_id)
    if active:
        raise HTTPException(
            status_code=409, detail="This pipeline is still running. Stop it first."
        )
    # lookup() reads "not active" when Redis cannot answer, which would let a run
    # live on another worker through. Production refuses instead, as try_register does.
    if settings.ENVIRONMENT == "production" and not await _run_store.is_authoritative():
        raise HTTPException(
            status_code=503,
            detail="Run state is unavailable. Retry shortly.",
            headers={"Retry-After": "10"},
        )


async def _check_pipeline_ownership(pipeline_id: str, user: User) -> bool:
    """Return True if *user* is allowed to access *pipeline_id*.

    Fails closed: an unknown pipeline (no ownership record) or a lookup
    error both deny, rather than the old JSON-file behavior where any read
    failure collapsed to "no owner" and every caller treated that as
    "world-accessible".
    """
    # Admins can access any pipeline
    if hasattr(user, "scopes") and Scope.ADMIN.value in user.scopes:
        return True
    # Imported inline (not at module top) so tests can patch
    # get_pipeline_ownership_repo on the owning module and have it take
    # effect here -- a top-level `from ... import` binds the function
    # object once at import time and would not see a later patch.
    from reasoner.core.ports.pipeline_ownership_port import is_authorized
    from reasoner.infrastructure.persistence.pipeline_ownership_repo import (
        ensure_pipeline_ownership_backfilled,
        get_pipeline_ownership_repo,
    )
    try:
        await ensure_pipeline_ownership_backfilled()
        record = await get_pipeline_ownership_repo().get_owner(pipeline_id)
    except Exception:
        logger.warning(
            "Pipeline ownership lookup failed for %s; denying access (fail closed)",
            pipeline_id,
            exc_info=True,
        )
        return False
    return is_authorized(record, str(user.id))


@router.get("/api/events/stats")
async def get_event_stats(user: User = Depends(require_admin_scope)):
    """Get event store statistics (global counts, so admin only)."""
    try:
        event_store, _ = components.get_architecture_components()
        stats = await event_store.get_stats()
        return stats
    except Exception as e:
        logger.error(f"Event stats error: {e}")
        raise HTTPException(status_code=500, detail="Internal server error") from e


@router.get("/api/pipelines")
async def list_pipelines(
    user: User = Depends(require_key_scope("history:read")),
    limit: int = Query(50, ge=1, le=500),
    offset: int = Query(0, ge=0),
    status: str | None = None,
):
    """List pipelines from event store."""
    try:
        event_store, _ = components.get_architecture_components()
        # The owner filter goes into the query, so a page is a page of the
        # caller's own pipelines. Paging the global list and filtering each row
        # afterwards returned short or empty pages for a user whose pipelines
        # sat deep in it, and read one ownership row per pipeline.
        aggregate_ids: list[str] | None = None
        if not (hasattr(user, "scopes") and Scope.ADMIN.value in user.scopes):
            from reasoner.infrastructure.persistence.pipeline_ownership_repo import (
                ensure_pipeline_ownership_backfilled,
                get_pipeline_ownership_repo,
            )
            try:
                await ensure_pipeline_ownership_backfilled()
                aggregate_ids = await get_pipeline_ownership_repo().list_pipeline_ids_for_user(
                    str(user.id)
                )
            except Exception:
                logger.warning(
                    "Pipeline ownership lookup failed during list; returning none (fail closed)",
                    exc_info=True,
                )
                return {"pipelines": [], "total": 0}
        pipelines = await event_store.list_pipelines(
            limit=limit,
            offset=offset,
            status=status,
            aggregate_ids=aggregate_ids,
        )
        total = await event_store.count_pipelines(status=status, aggregate_ids=aggregate_ids)
        return {"pipelines": pipelines, "total": total}
    except Exception as e:
        logger.error(f"List pipelines error: {e}")
        raise HTTPException(status_code=500, detail="Internal server error") from e


@router.get("/api/pipelines/{pipeline_id}")
async def get_pipeline_status(
    pipeline_id: str,
    user: User = Depends(require_key_scope("history:read")),
):
    """Get pipeline status from event store."""
    if not await _check_pipeline_ownership(pipeline_id, user):
        raise HTTPException(status_code=403, detail="Not authorized to access this pipeline")
    try:
        event_store, handler_registry = components.get_architecture_components()

        query = GetPipelineStatusQuery(
            query_id=f"status-{pipeline_id}",
            timestamp=time.time(),
            pipeline_id=pipeline_id,
        )

        result = await handler_registry.handle_query(query)
        return result
    except Exception as e:
        logger.error(f"Get pipeline error: {e}")
        raise HTTPException(status_code=500, detail="Internal server error") from e


@router.post("/api/pipelines/{pipeline_id}/resume")
async def resume_pipeline(
    pipeline_id: str,
    user: User = Depends(require_key_scope(RUN_SCOPE)),
    csrf_checked=Depends(require_csrf),
):
    """Resume a paused/failed pipeline from event history."""
    if not await _check_pipeline_ownership(pipeline_id, user):
        raise HTTPException(status_code=403, detail="Not authorized to access this pipeline")
    try:
        from reasoner.application.commands import ResumePipelineCommand

        _, handler_registry = components.get_architecture_components()
        command = ResumePipelineCommand(
            command_id=f"resume-{pipeline_id}",
            timestamp=time.time(),
            pipeline_id=pipeline_id,
        )
        result = await handler_registry.handle_command(command)
        return result
    except ValueError as e:
        return {"error": str(e), "can_resume": False}
    except Exception as e:
        logger.error(f"Resume pipeline error: {e}")
        raise HTTPException(status_code=500, detail="Internal server error") from e


@router.post("/api/pipelines/{pipeline_id}/resume-stream")
async def resume_pipeline_stream(
    pipeline_id: str,
    request: Request,
    user: User = Depends(get_current_user),
    rate_limit_checked=Depends(check_rate_limit),
    quota=Depends(check_quota_if_authenticated),
    credits_checked=Depends(require_credits_if_authenticated),
    csrf_checked=Depends(require_csrf),
):
    """Resume a pipeline by reconstructing its context and starting a fresh stream.

    This is a "resume-as-restart" approach: the pipeline's problem, preset, and
    prior synthesis are recovered from the event store, then a new run is started.
    The original pipeline metadata is returned in the first SSE event.

    A resume is a full, billed run, admitted and metered like ``/api/run``. It
    reserves the full preset estimate (plan Q3); the true-up then charges what the
    run actually cost (docs/plans/audit-remediation-2-2026-10-20.md BIL-11).
    """
    if not await _check_pipeline_ownership(pipeline_id, user):
        raise HTTPException(status_code=403, detail="Not authorized to access this pipeline")

    from reasoner.api.schemas import RunRequest
    from reasoner.api.serializers import _event
    from reasoner.api.streaming import run_stream
    from reasoner.application.commands import ResumePipelineCommand
    from reasoner.domain.preset_core import retired_to_multi_perspective

    _, handler_registry = components.get_architecture_components()
    command = ResumePipelineCommand(
        command_id=f"resume-stream-{pipeline_id}",
        timestamp=time.time(),
        pipeline_id=pipeline_id,
    )

    try:
        result = await handler_registry.handle_command(command)
    except ValueError as e:
        return {"error": str(e), "can_resume": False}
    except Exception as e:
        logger.error(f"Resume stream error: {e}")
        raise HTTPException(status_code=500, detail="Internal server error") from e

    problem = result.get("problem", "")
    # A run saved on a removed method (cross-language-*, subagent-*, image-gen-*)
    # ran multi-perspective, so it resumes on that preset rather than failing
    # RunRequest's check that refuses those ids on a new run.
    preset = retired_to_multi_perspective(result.get("preset", "auto-budget"))

    if not problem:
        return {"error": "Recovered problem is empty", "can_resume": False}

    try:
        req = RunRequest(
            problem=problem,
            preset=preset,
            top_k=2,
            sequential=False,
            no_cache=True,
            client_run_id=pipeline_id,
        )
    except ValidationError as e:
        # A run saved under an older rule (hunt 2026-12-31 #13). Not a server fault.
        reason = "; ".join(err["msg"] for err in e.errors())
        raise HTTPException(
            status_code=422, detail=f"This run cannot be resumed: {reason}"
        ) from e

    await _refuse_if_running(pipeline_id)
    # The run is recorded under the pipeline's owner. An admin resuming another
    # user's pipeline ran it under the admin's id, so the run's ownership claim
    # conflicted with the owner mid-stream, after admission had held credits.
    from reasoner.infrastructure.persistence.pipeline_ownership_repo import (
        get_pipeline_ownership_repo,
    )
    record = await get_pipeline_ownership_repo().get_owner(pipeline_id)
    run_user_id = record.user_id if record is not None else str(user.id)
    # No client_run_id claim: the pipeline id is not a fresh idempotency key,
    # and each resume gets its own ledger reference under this prefix.
    adm = await admit_run(
        request, user=user, problem=problem, preset=preset, kind=f"resume:{pipeline_id}",
        # Two concurrent resumes share run_id=pipeline_id, so they would share the
        # cancel flag and one event stream.
        exclusive=f"resume:{pipeline_id}",
    )

    async def stream_with_resume_meta():
        yield _event({
            "type": "resume_meta",
            "original_pipeline_id": pipeline_id,
            "phases_completed": result.get("phases_completed", []),
            "previous_synthesis": result.get("previous_synthesis", ""),
        })
        async for chunk in run_stream(req, user_id=run_user_id):
            yield chunk

    tier = await run_tier_label(user, request)
    return MeteredSSEResponse(
        metered(
            stream_with_resume_meta(),
            adm.run_context(tier=tier),
            CreditSink(),
            PrometheusObserver(tier=tier, preset=preset),
        ),
        adm,
    )


@router.delete("/api/pipelines/{pipeline_id}")
async def delete_pipeline(
    pipeline_id: str,
    user: User = Depends(require_key_scope("history:delete")),
    csrf_checked=Depends(require_csrf),
):
    """Delete pipeline and all events (GDPR compliance)."""
    if not await _check_pipeline_ownership(pipeline_id, user):
        raise HTTPException(status_code=403, detail="Not authorized to access this pipeline")
    await _refuse_if_running(pipeline_id)
    try:
        event_store, _ = components.get_architecture_components()
        await event_store.delete_aggregate(pipeline_id)
        return {"status": "deleted", "pipeline_id": pipeline_id}
    except Exception as e:
        logger.error(f"Delete pipeline error: {e}")
        raise HTTPException(status_code=500, detail="Internal server error") from e
