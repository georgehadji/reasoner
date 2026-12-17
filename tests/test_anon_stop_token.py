"""Anonymous runs are stopped with a per-run token, not by naming their id.

An anonymous run had no owner, so /api/stop cancelled it for anyone who knew
the run id. Each anonymous run now gets a random stop token, sent only on its
own SSE stream; the run store keeps the token's hash as the owner, and
/api/stop needs the token in ``X-Stop-Token``.
"""

from __future__ import annotations

import json
from unittest.mock import AsyncMock

import pytest

from reasoner.api.stop_token import (
    is_anonymous_owner,
    new_anonymous_owner,
    stop_token_matches,
)
from tests.test_phase_quality_gate import _execute, harness  # noqa: F401 (fixture)
from tests.test_saas_stop_ownership import (  # noqa: F401 (fixtures)
    _run,
    stop_client,
    user_a_token,
)


def test_a_token_matches_only_its_own_owner():
    token, owner = new_anonymous_owner()
    other_token, other_owner = new_anonymous_owner()

    assert is_anonymous_owner(owner)
    assert token not in owner  # only the hash is stored
    assert stop_token_matches(owner, token)
    assert not stop_token_matches(owner, other_token)
    assert not stop_token_matches(owner, None)
    assert not stop_token_matches(owner, "")
    # A signed-in owner is never matched by a token, even its own id.
    assert not stop_token_matches("11111111-1111-1111-1111-111111111111", token)


def _stop(client, sign_csrf, run_id, *, token=None, bearer=None):
    headers = {"X-CSRF-Token": sign_csrf("test-csrf")}
    if token is not None:
        headers["X-Stop-Token"] = token
    if bearer is not None:
        headers["Authorization"] = f"Bearer {bearer}"
    return client.post(f"/api/stop?run_id={run_id}", headers=headers)


def test_an_anonymous_run_stops_only_with_its_token(stop_client, user_a_token):  # noqa: F811
    client, store, sign_csrf = stop_client
    token, owner = new_anonymous_owner()
    other_token, _ = new_anonymous_owner()
    _run(store.add("run-anon", user_id=owner))

    assert _stop(client, sign_csrf, "run-anon").status_code == 403
    assert _stop(client, sign_csrf, "run-anon", token=other_token).status_code == 403
    assert _stop(client, sign_csrf, "run-anon", bearer=user_a_token).status_code == 403
    assert not _run(store.is_cancelled("run-anon"))

    resp = _stop(client, sign_csrf, "run-anon", token=token)
    assert resp.status_code == 200
    assert resp.json()["cancelled"] == ["run-anon"]


def test_a_token_does_not_stop_a_signed_in_users_run(stop_client):  # noqa: F811
    client, store, sign_csrf = stop_client
    token, _ = new_anonymous_owner()
    _run(store.add("run-a", user_id="11111111-1111-1111-1111-111111111111"))

    assert _stop(client, sign_csrf, "run-a", token=token).status_code == 403
    assert not _run(store.is_cancelled("run-a"))


@pytest.mark.asyncio
async def test_an_anonymous_run_sends_its_token_on_its_own_stream_only(harness, monkeypatch):  # noqa: F811
    import reasoner.api.execution.pipeline as mod

    owners: list[str | None] = []
    real_add = mod._run_store.add

    async def _add(run_id, user_id=None):
        owners.append(user_id)
        return await real_add(run_id, user_id=user_id)

    broadcast: list[dict] = []
    monkeypatch.setattr(mod._run_store, "add", _add)
    monkeypatch.setattr(
        mod.StreamingConnectionContext, "tracked_broadcast",
        lambda self, payload: broadcast.append(payload),
    )

    events, _ = await _execute(harness)

    connecting = next(e for e in events if e.get("type") == "connecting")
    assert stop_token_matches(owners[0], connecting["stop_token"])
    assert all("stop_token" not in e for e in broadcast)
    assert any(e.get("type") == "connecting" for e in broadcast)


@pytest.mark.asyncio
async def test_the_run_cache_never_stores_a_stop_token(monkeypatch):
    from reasoner.api import streaming
    from reasoner.api.schemas import RunRequest

    async def _fake_run_stream(*a, **k):
        yield "data: " + json.dumps({"type": "connecting", "stop_token": "secret"}) + "\n\n"
        yield "data: " + json.dumps({"type": "done"}) + "\n\n"

    save = AsyncMock()
    monkeypatch.setattr(streaming, "run_stream", _fake_run_stream)
    monkeypatch.setattr(streaming, "_load_cache", AsyncMock(return_value=None))
    monkeypatch.setattr(streaming, "_save_cache", save)
    chunks = [
        c async for c in streaming.run_stream_cached(
            RunRequest(problem="a perfectly normal problem"), user_id="u1",
            preset_service=object(), pipeline_service=object(),
        )
    ]

    assert "secret" in chunks[0]  # the caller still gets it
    saved = save.await_args.args[1]
    assert [e["type"] for e in saved] == ["connecting", "done"]
    assert all("stop_token" not in e for e in saved)


def test_a_cross_origin_browser_may_send_the_stop_token_header():
    """A preflight refuses any header CORS does not list, so the stop never left."""
    from starlette.middleware.cors import CORSMiddleware

    from reasoner.api import app

    cors = next(m for m in app.user_middleware if m.cls is CORSMiddleware)
    assert "x-stop-token" in cors.kwargs["allow_headers"]
