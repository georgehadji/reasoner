"""Every /api/admin route refuses callers without the admin key (audit 8 WS7-5).

These routes replay billing webhooks, settle unsettled runs and sweep credit
reservations. The guard lives in a `_require_admin(request)` call at the top
of each handler, so a handler that loses the call stays reachable by any
signed-in user. The denial cases walk the router itself: a new route is
covered the day it is added.
"""

from __future__ import annotations

import re
from unittest.mock import AsyncMock, patch

import pytest
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient

from reasoner.api import app
from reasoner.api.routes import admin
from reasoner.core.settings import settings
from reasoner.infrastructure import auth as auth_module
from reasoner.infrastructure.auth.local_adapter import LocalAuthAdapter

ADMIN_KEY = "test-admin-key"
_GUARD_DETAILS = {"Invalid admin key", "Admin scope required"}


def _admin_routes() -> list[tuple[str, str]]:
    routes = []
    for route in admin.router.routes:
        assert isinstance(route, APIRoute)
        path = re.sub(r"\{[^}]+\}", "x", route.path)
        routes += [(method, path) for method in sorted(route.methods)]
    return routes


@pytest.fixture
def tokens(monkeypatch):
    monkeypatch.setattr(settings, "ADMIN_API_KEY", ADMIN_KEY)
    adapter = LocalAuthAdapter()
    monkeypatch.setattr(auth_module, "_auth_adapter", adapter)
    return {
        "user": adapter.create_token("22222222-2222-2222-2222-222222222222", "u@example.com"),
        "admin": adapter.create_token(
            "11111111-1111-1111-1111-111111111111", "a@example.com", scopes=["admin"]
        ),
    }


def _call(method: str, path: str, token: str, key: str | None):
    headers = {"Authorization": f"Bearer {token}"}
    if key is not None:
        headers["X-Admin-Key"] = key
    return TestClient(app).request(method, path, headers=headers)


def test_router_is_not_empty():
    assert len(_admin_routes()) >= 9


@pytest.mark.parametrize("method,path", _admin_routes())
@pytest.mark.parametrize(
    "case,key,production",
    [
        ("no key", None, False),
        ("wrong key", "not-the-key", False),
        ("right key, no admin scope, production", ADMIN_KEY, True),
    ],
)
def test_admin_route_refuses(tokens, monkeypatch, method, path, case, key, production):
    if production:
        monkeypatch.setattr(settings, "ENVIRONMENT", "production")
    response = _call(method, path, tokens["user"], key)
    assert response.status_code == 403, (case, response.text)
    # api/error_handler.py returns the HTTPException detail as "error".
    assert response.json()["error"] in _GUARD_DETAILS


def test_unset_admin_key_never_matches_an_empty_header(tokens, monkeypatch):
    monkeypatch.setattr(settings, "ADMIN_API_KEY", "")
    response = _call("POST", "/api/admin/billing/dead-letter/replay", tokens["user"], "")
    assert response.status_code == 403


@pytest.mark.parametrize(
    "method,path,target",
    [
        (
            "POST",
            "/api/admin/billing/dead-letter/replay",
            "reasoner.infrastructure.billing.webhooks.replay_failed_webhooks",
        ),
        (
            "GET",
            "/api/admin/dead-letter",
            "reasoner.application.services.deadletter_replay_service."
            "EventBusReplayService.list_events",
        ),
    ],
)
def test_admin_with_key_and_scope_reaches_the_service(tokens, monkeypatch, method, path, target):
    monkeypatch.setattr(settings, "ENVIRONMENT", "production")
    with patch(target, new=AsyncMock(return_value={"replayed": 0})) as service:
        response = _call(method, path, tokens["admin"], ADMIN_KEY)
    assert response.status_code == 200, response.text
    service.assert_awaited_once()
