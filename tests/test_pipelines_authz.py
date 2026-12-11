"""Tests for _check_pipeline_ownership (api/routes/pipelines.py).

Exercises the fail-closed rewrite against a real, isolated
PipelineOwnershipRepository — an unknown pipeline or a storage error must
both deny for a non-admin user, where the old JSON-file-backed version
allowed both (see docs/plans/pipeline-ownership-authz-hardening.md).
"""

from __future__ import annotations

from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

import pytest

from reasoner.api.routes.pipelines import _check_pipeline_ownership
from reasoner.domain.saas import User
from reasoner.infrastructure.persistence.pipeline_ownership_repo import (
    PipelineOwnershipRepository,
)


def _user(user_id=None, scopes: set[str] | None = None) -> User:
    return User(
        id=user_id or uuid4(),
        email="user@example.com",
        scopes=scopes or set(),
    )


@pytest.fixture
def ownership_repo(tmp_path: Path):
    repo = PipelineOwnershipRepository(db_path=tmp_path / "authz_test.db")
    with patch(
        "reasoner.infrastructure.persistence.pipeline_ownership_repo.get_pipeline_ownership_repo",
        return_value=repo,
    ):
        yield repo


@pytest.mark.asyncio
async def test_owner_is_authorized(ownership_repo):
    user = _user()
    await ownership_repo.set_owner("p1", str(user.id), "p1")
    assert await _check_pipeline_ownership("p1", user) is True


@pytest.mark.asyncio
async def test_non_owner_is_denied(ownership_repo):
    owner = _user()
    other = _user()
    await ownership_repo.set_owner("p1", str(owner.id), "p1")
    assert await _check_pipeline_ownership("p1", other) is False


@pytest.mark.asyncio
async def test_admin_bypasses_ownership(ownership_repo):
    owner = _user()
    admin = _user(scopes={"admin"})
    await ownership_repo.set_owner("p1", str(owner.id), "p1")
    assert await _check_pipeline_ownership("p1", admin) is True


@pytest.mark.asyncio
async def test_unknown_pipeline_denied_for_non_admin(ownership_repo):
    """Fail closed: no ownership record at all is NOT world-accessible."""
    user = _user()
    assert await _check_pipeline_ownership("never-recorded", user) is False


@pytest.mark.asyncio
async def test_anonymous_owner_denied_to_signed_in_users(ownership_repo):
    """An anonymous run is not open to every signed-in user who learns its id:
    they could read the question and answer, resume it or delete it."""
    user = _user()
    await ownership_repo.set_owner("anon-pipeline", None, "anon-pipeline")
    assert await _check_pipeline_ownership("anon-pipeline", user) is False


@pytest.mark.asyncio
async def test_lookup_error_denied_for_non_admin():
    """A storage error must deny, not be treated as 'no owner recorded'."""
    user = _user()
    with patch(
        "reasoner.infrastructure.persistence.pipeline_ownership_repo.get_pipeline_ownership_repo",
        side_effect=RuntimeError("db is on fire"),
    ):
        assert await _check_pipeline_ownership("p1", user) is False


@pytest.mark.asyncio
async def test_admin_bypasses_even_on_lookup_error():
    """Admin scope short-circuits before any ownership lookup, so a broken
    store can never lock out an admin."""
    admin = _user(scopes={"admin"})
    with patch(
        "reasoner.infrastructure.persistence.pipeline_ownership_repo.get_pipeline_ownership_repo",
        side_effect=RuntimeError("db is on fire"),
    ):
        assert await _check_pipeline_ownership("p1", admin) is True


@pytest.mark.asyncio
async def test_live_run_cannot_be_deleted_or_resumed():
    """A delete during a live run let it write the erased rows back; a resume
    re-registered the same run id and left one run unstoppable (defect audit
    D3, D4). Both answer 409 until the run ends."""
    from unittest.mock import AsyncMock, MagicMock

    from fastapi import HTTPException

    from reasoner.api.routes import pipelines

    store = MagicMock()
    with (
        patch.object(pipelines, "_check_pipeline_ownership", AsyncMock(return_value=True)),
        patch.object(pipelines._run_store, "lookup", AsyncMock(return_value=(True, "u"))),
        patch.object(pipelines.components, "get_architecture_components",
                     return_value=(store, None)),
    ):
        with pytest.raises(HTTPException) as exc:
            await pipelines.delete_pipeline("p1", user=_user(), csrf_checked=None)
        assert exc.value.status_code == 409
        store.delete_aggregate.assert_not_called()

        with pytest.raises(HTTPException) as exc:
            await pipelines._refuse_if_running("p1")
        assert exc.value.status_code == 409


@pytest.mark.asyncio
async def test_unknown_run_state_refuses_in_production_only(monkeypatch):
    """With Redis unable to answer, lookup() reads a run on another worker as
    not active. Production answers 503 rather than let a delete through."""
    from unittest.mock import AsyncMock

    from fastapi import HTTPException

    from reasoner.api.routes import pipelines

    monkeypatch.setattr(pipelines._run_store, "lookup", AsyncMock(return_value=(False, None)))
    monkeypatch.setattr(pipelines._run_store, "is_authoritative", AsyncMock(return_value=False))
    monkeypatch.setattr(pipelines.settings, "ENVIRONMENT", "production")
    with pytest.raises(HTTPException) as exc:
        await pipelines._refuse_if_running("p1")
    assert exc.value.status_code == 503

    monkeypatch.setattr(pipelines.settings, "ENVIRONMENT", "development")
    await pipelines._refuse_if_running("p1")  # no Redis in dev is normal


@pytest.mark.asyncio
async def test_finished_run_can_be_deleted():
    from unittest.mock import AsyncMock, MagicMock

    from reasoner.api.routes import pipelines

    store = MagicMock(delete_aggregate=AsyncMock())
    with (
        patch.object(pipelines, "_check_pipeline_ownership", AsyncMock(return_value=True)),
        patch.object(pipelines._run_store, "lookup", AsyncMock(return_value=(False, None))),
        patch.object(pipelines.components, "get_architecture_components",
                     return_value=(store, None)),
    ):
        result = await pipelines.delete_pipeline("p1", user=_user(), csrf_checked=None)
    assert result["status"] == "deleted"
    store.delete_aggregate.assert_awaited_once_with("p1")
