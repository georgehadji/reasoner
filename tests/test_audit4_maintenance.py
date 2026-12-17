"""Audit 4 follow-up: maintenance, compaction and admin resume.

One error outside a job's guard ended the maintenance loop for the worker's
life; a failed compaction batch was only logged; compaction kept a crashed
run's history (and its problem text) forever because only terminal statuses
were pruned; and an admin resuming another user's pipeline failed mid-stream
on the pipeline's ownership claim.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

pytestmark = pytest.mark.unit


@pytest.mark.asyncio
async def test_maintenance_loop_survives_an_error_outside_the_jobs(monkeypatch):
    from reasoner.api import maintenance

    calls = {"n": 0}

    async def _once():
        calls["n"] += 1
        if calls["n"] == 1:
            raise ImportError("cron failed to import")
        raise asyncio.CancelledError  # ends the loop on the second pass

    seen: list = []
    monkeypatch.setattr(maintenance, "run_maintenance_once", _once)
    monkeypatch.setattr(maintenance, "MAINTENANCE_START_JITTER_SECONDS", 0)
    monkeypatch.setattr(maintenance, "MAINTENANCE_INTERVAL_SECONDS", 0)
    monkeypatch.setattr(maintenance, "degraded", lambda site, fb, **k: seen.append(site))

    with pytest.raises(asyncio.CancelledError):
        await maintenance.maintenance_loop()

    assert calls["n"] == 2, "the loop ran again after the error"
    assert seen == ["maintenance.run"]


@pytest.mark.asyncio
async def test_a_failed_compaction_batch_is_counted(monkeypatch):
    from reasoner.application.services import compaction_service

    seen: list = []
    monkeypatch.setattr(compaction_service, "degraded", lambda site, fb, **k: seen.append(site))

    async def _prune(**kwargs):
        raise OSError("disk full")

    service = compaction_service.CompactionService(event_store=None)
    assert await service._drain(_prune, datetime.now(tz=UTC)) == (0, 0)
    assert seen == ["compaction.batch"]


@pytest.mark.asyncio
async def test_compaction_removes_a_crashed_runs_history_past_retention(tmp_path):
    from reasoner.infrastructure.persistence.event_store import EventStore

    store = EventStore(tmp_path / "events.db")
    conn = store._get_connection()
    old, now = "2000-01-01 00:00:00", datetime.now(tz=UTC).strftime("%Y-%m-%d %H:%M:%S")
    for agg, status, stamp in (("crashed", "running", old), ("live", "running", now)):
        conn.execute(
            "INSERT INTO aggregates (aggregate_id, aggregate_type, current_version, status, "
            "problem, updated_at) VALUES (?, 'pipeline', 1, ?, 'SECRET', ?)",
            (agg, status, stamp),
        )
        conn.execute(
            "INSERT INTO events (event_id, event_type, aggregate_id, version, timestamp, "
            "payload, created_at) VALUES (?, 'pipeline_started', ?, 1, 0, '{}', ?)",
            (f"e-{agg}", agg, stamp),
        )
    conn.commit()

    deleted = await store.prune_events_before(cutoff=datetime.now(tz=UTC) - timedelta(days=90))

    assert deleted == 1
    left = {r[0] for r in conn.execute("SELECT aggregate_id FROM aggregates")}
    assert left == {"live"}, "the crashed run's row, problem text included, is gone"


@pytest.mark.asyncio
async def test_admin_resume_runs_under_the_pipelines_owner(monkeypatch):
    from reasoner.api import streaming
    from reasoner.api.routes import pipelines
    from reasoner.infrastructure.persistence import pipeline_ownership_repo

    seen: list = []

    async def _run_stream(req, user_id=None, **kwargs):
        seen.append(user_id)
        yield "data: {}\n\n"

    monkeypatch.setattr(streaming, "run_stream", _run_stream)
    monkeypatch.setattr(pipelines, "_check_pipeline_ownership", AsyncMock(return_value=True))
    monkeypatch.setattr(pipelines, "_refuse_if_running", AsyncMock())
    monkeypatch.setattr(pipelines.components, "get_architecture_components", lambda: (
        None,
        SimpleNamespace(handle_command=AsyncMock(
            return_value={"problem": "p", "preset": "auto-budget"})),
    ))
    monkeypatch.setattr(pipelines, "admit_run", AsyncMock(
        return_value=SimpleNamespace(run_context=lambda **k: None)))
    monkeypatch.setattr(pipelines, "run_tier_label", AsyncMock(return_value="free"))
    monkeypatch.setattr(pipelines, "metered", lambda stream, *a, **k: stream)
    monkeypatch.setattr(pipelines, "MeteredSSEResponse", lambda gen, adm: gen)
    monkeypatch.setattr(pipelines, "CreditSink", MagicMock())
    monkeypatch.setattr(pipelines, "PrometheusObserver", MagicMock())
    monkeypatch.setattr(pipeline_ownership_repo, "get_pipeline_ownership_repo", lambda: SimpleNamespace(
        get_owner=AsyncMock(return_value=SimpleNamespace(user_id="owner-1"))))

    admin = SimpleNamespace(id="admin-1", scopes=["admin"])
    body = await pipelines.resume_pipeline_stream("pipe-1", request=SimpleNamespace(), user=admin)
    [chunk async for chunk in body]

    assert seen == ["owner-1"]
