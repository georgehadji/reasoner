"""Tests for run cancellation ownership (SEC-016)."""

from __future__ import annotations

import asyncio

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from reasoner.infrastructure.redis.in_memory import RunStateStore
from reasoner.infrastructure.auth import set_auth_adapter
from reasoner.infrastructure.auth.local_adapter import LocalAuthAdapter



def _run(coro):
    """Run *coro* on this thread's event loop, creating one if absent.

    ``asyncio.get_event_loop()`` raises RuntimeError on 3.12 once anything in the
    same xdist worker has left the thread without a current loop -- pytest-asyncio
    unsets it after each async test, so whether these four sync tests pass came
    down to which files the worker happened to schedule first. Creating a loop on
    demand keeps the previous behaviour (one ambient loop, reused) instead of
    asyncio.run(), which would build and close a fresh loop per call and rebind
    any loop-affine primitive the store holds before TestClient touches it.
    """
    try:
        loop = asyncio.get_event_loop()
    except RuntimeError:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
    return loop.run_until_complete(coro)


@pytest.fixture
def run_store():
    """Fresh RunStateStore for each test."""
    store = RunStateStore()
    return store


@pytest.fixture
def stop_client(monkeypatch):
    """Build a TestClient with the stop endpoint mounted."""
    monkeypatch.setenv("JWT_SECRET_KEY", "test-secret-key-for-local-auth-adapter-only")
    adapter = LocalAuthAdapter(secret="test-secret-key-for-local-auth-adapter-only")
    set_auth_adapter(adapter)

    # Use a fresh RunStateManager with its own fallback store
    from reasoner.infrastructure.redis.run_state import RunStateManager
    fresh_manager = RunStateManager()

    # Patch both the source module AND the route module that imported it
    from reasoner.api.routes import run as api_module
    import reasoner.infrastructure.redis.run_state as redis_run_state_module
    monkeypatch.setattr(redis_run_state_module, "_run_state_manager", fresh_manager)
    monkeypatch.setattr(api_module, "_run_store", fresh_manager)

    app = FastAPI()

    # Import the stop endpoint logic directly
    from reasoner.api.routes.run import stop_pipeline

    app.post("/api/stop")(stop_pipeline)

    # Also need CSRF token generation
    from reasoner.api.csrf import sign_csrf_token

    client = TestClient(app)
    yield client, fresh_manager, sign_csrf_token
    set_auth_adapter(None)


@pytest.fixture
def user_a_token():
    adapter = LocalAuthAdapter(secret="test-secret-key-for-local-auth-adapter-only")
    return adapter.create_token("11111111-1111-1111-1111-111111111111", "user-a@example.com")


@pytest.fixture
def user_b_token():
    adapter = LocalAuthAdapter(secret="test-secret-key-for-local-auth-adapter-only")
    return adapter.create_token("22222222-2222-2222-2222-222222222222", "user-b@example.com")


# ── RunStateStore unit tests ──


@pytest.mark.asyncio
async def test_run_store_tracks_owner(run_store):
    """RunStateStore.add() stores user_id and get_owner() retrieves it."""
    await run_store.add("run-1", user_id="user-a")
    assert run_store.get_owner("run-1") == "user-a"


@pytest.mark.asyncio
async def test_run_store_owner_none_for_anonymous(run_store):
    """RunStateStore.add() without user_id stores None."""
    await run_store.add("run-1")
    assert run_store.get_owner("run-1") is None


@pytest.mark.asyncio
async def test_run_store_remove_clears_owner(run_store):
    """remove() clears the owner mapping."""
    await run_store.add("run-1", user_id="user-a")
    await run_store.remove("run-1")
    assert run_store.get_owner("run-1") is None


@pytest.mark.asyncio
async def test_run_store_reset_clears_all_owners(run_store):
    """reset() clears all owner mappings."""
    await run_store.add("run-1", user_id="user-a")
    await run_store.add("run-2", user_id="user-b")
    await run_store.reset()
    assert run_store.get_owner("run-1") is None
    assert run_store.get_owner("run-2") is None


# ── Route-level tests ──


def test_stop_specific_run_requires_auth_when_owned(
    stop_client, user_a_token, user_b_token
):
    """User B cannot cancel User A's run."""
    client, store, sign_csrf = stop_client
    _run(
        store.add("run-a", user_id="11111111-1111-1111-1111-111111111111")
    )

    csrf = sign_csrf("test-csrf")
    resp = client.post(
        "/api/stop?run_id=run-a",
        headers={
            "Authorization": f"Bearer {user_b_token}",
            "X-CSRF-Token": csrf,
        },
    )
    assert resp.status_code == 403
    assert "Cannot cancel another user's run" in resp.json()["detail"]


def test_stop_specific_run_owner_can_cancel(
    stop_client, user_a_token
):
    """User A can cancel their own run."""
    client, store, sign_csrf = stop_client
    _run(
        store.add("run-a", user_id="11111111-1111-1111-1111-111111111111")
    )

    csrf = sign_csrf("test-csrf")
    resp = client.post(
        "/api/stop?run_id=run-a",
        headers={
            "Authorization": f"Bearer {user_a_token}",
            "X-CSRF-Token": csrf,
        },
    )
    assert resp.status_code == 200
    assert resp.json()["cancelled"] == ["run-a"]


def test_http_stop_records_user_stopped_once(
    stop_client, user_a_token, monkeypatch
):
    """/api/stop runs StopPipelineCommand: one user_stopped event, run cancelled.

    Before audit 8 WS1-9 the route cancelled the run store directly, so the
    handler that records the event never ran on the real path.
    """
    from reasoner.api.routes import run as api_module
    from reasoner.application.handlers.handlers import HandlerRegistry

    saved = []

    class FakeEventStore:
        async def save_events(self, events):
            saved.extend(events)

    registry = HandlerRegistry(llm_router=None, event_store=FakeEventStore())
    monkeypatch.setattr("reasoner.api.components.get_architecture_components", lambda: (None, registry))

    client, store, sign_csrf = stop_client
    _run(store.add("run-a", user_id="11111111-1111-1111-1111-111111111111"))
    resp = client.post(
        "/api/stop?run_id=run-a",
        headers={"Authorization": f"Bearer {user_a_token}", "X-CSRF-Token": sign_csrf("test-csrf")},
    )

    assert resp.status_code == 200
    assert [e.phase_name for e in saved] == ["user_stopped"]
    assert _run(store.is_cancelled("run-a"))


def test_stop_ownerless_run_is_refused_without_a_token(
    stop_client, user_a_token
):
    """A run with no owner and no stop token cannot be stopped by naming its id.

    It used to be: any caller who knew the id could cancel it.
    """
    client, store, sign_csrf = stop_client
    _run(store.add("run-anon"))

    csrf = sign_csrf("test-csrf")
    resp = client.post(
        "/api/stop?run_id=run-anon",
        headers={
            "Authorization": f"Bearer {user_a_token}",
            "X-CSRF-Token": csrf,
        },
    )
    assert resp.status_code == 403
    assert not _run(store.is_cancelled("run-anon"))


def test_stop_nonexistent_run_returns_not_found(
    stop_client, user_a_token
):
    """Stopping a non-existent run returns 200 with empty cancelled list."""
    client, store, sign_csrf = stop_client

    csrf = sign_csrf("test-csrf")
    resp = client.post(
        "/api/stop?run_id=nonexistent",
        headers={
            "Authorization": f"Bearer {user_a_token}",
            "X-CSRF-Token": csrf,
        },
    )
    assert resp.status_code == 200
    assert resp.json()["status"] == "not found"
    assert resp.json()["cancelled"] == []


def test_global_stop_requires_auth(stop_client):
    """Global stop (no run_id) requires authentication."""
    client, store, sign_csrf = stop_client
    _run(store.add("run-1"))

    csrf = sign_csrf("test-csrf")
    resp = client.post(
        "/api/stop",
        headers={"X-CSRF-Token": csrf},
    )
    assert resp.status_code == 401


def test_global_stop_survives_a_failed_record(stop_client, monkeypatch):
    """One run's stop_run failing must not 500 the global stop or skip the rest.

    request_cancel_all() has already cancelled every run, so the per-run
    StopPipelineCommand only records user_stopped (audit 8 Phase 6 review).
    """
    from reasoner.api.routes import run as api_module

    adapter = LocalAuthAdapter(secret="test-secret-key-for-local-auth-adapter-only")
    admin = adapter.create_token(
        "33333333-3333-3333-3333-333333333333", "admin@example.com", scopes=["admin"],
    )
    client, store, sign_csrf = stop_client
    _run(store.add("run-1"))
    _run(store.add("run-2"))
    seen = []

    async def failing_stop_run(run_id, reason="user_requested"):
        seen.append(run_id)
        raise RuntimeError("event store down")

    monkeypatch.setattr(api_module, "stop_run", failing_stop_run)
    resp = client.post(
        "/api/stop",
        headers={"Authorization": f"Bearer {admin}", "X-CSRF-Token": sign_csrf("test-csrf")},
    )

    assert resp.status_code == 200
    assert sorted(resp.json()["cancelled"]) == ["run-1", "run-2"]
    assert sorted(seen) == ["run-1", "run-2"]


def test_stop_run_cancels_when_registry_unavailable(stop_client, monkeypatch):
    """The cancel happens before, and without, the handler registry."""
    from reasoner.api.routes import run as api_module

    def no_registry():
        raise RuntimeError("event store unreachable")

    monkeypatch.setattr("reasoner.api.components.get_architecture_components", no_registry)
    _, store, _ = stop_client
    _run(store.add("run-x"))

    _run(api_module.stop_run("run-x"))

    assert _run(store.is_cancelled("run-x"))
