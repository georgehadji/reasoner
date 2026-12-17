"""Per-call authentication for MCP tools.

MCP tool calls are not FastAPI requests, so the HTTP dependency chain
(get_current_user, Depends(...)) does not apply here. Every tool still
authenticates through the same resolver the HTTP layer uses -- invoked
directly instead of through FastAPI's DI -- so there is no second key store
for the MCP surface, matching every other adapter in this plan.
"""

from __future__ import annotations

import os

from reasoner.domain.saas import User


class McpAuthError(Exception):
    """No usable credentials for this MCP call."""


def _http_request(ctx):
    """The Starlette request behind a streamable-HTTP call; None over stdio."""
    return getattr(getattr(ctx, "request_context", None), "request", None)


def _serves_stdio(ctx) -> bool:
    """Whether this call reached a server built for stdio (mcp_server.py)."""
    try:
        server = ctx.mcp_server
    except (AttributeError, ValueError):  # a bare test double, or no request
        return False
    return getattr(server, "reasoner_stdio", False) is True


def _bearer_token_from_context(ctx) -> str | None:
    """Pull a bearer token from wherever this transport carries one.

    Streamable-HTTP: the Authorization header on the underlying Starlette
    request. stdio: there is no per-call HTTP header, so REASONER_API_KEY
    from the server process's own environment stands in for it -- the whole
    process is the one authenticated caller. Only a server built for stdio
    takes that fallback: a missing request alone is not proof of stdio, and
    the hosted /mcp mount must never authenticate a caller as its own key.
    """
    request = _http_request(ctx)
    if request is not None:
        header = request.headers.get("authorization", "")
        if header.lower().startswith("bearer "):
            return header[7:].strip() or None
        return None
    if not _serves_stdio(ctx):
        return None
    return os.environ.get("REASONER_API_KEY")


async def resolve_caller(ctx, *, scope: str | None = None) -> User:
    """Resolve the authenticated User for this tool call.

    With ``scope``, an API key must hold it, as ``require_key_scope`` demands
    over HTTP; session tokens pass, because scopes only narrow keys.

    Raises McpAuthError -- never HTTPException, since this module has no
    FastAPI dependency -- so the tools' ``_caller_refusals`` block hands its text
    to the caller as a ToolError instead
    of a stack trace.
    """
    from reasoner.api.dependencies import _ensure_user_in_db, _looks_like_jwt, _resolve_auth_token
    from reasoner.domain.api_keys import key_allows, looks_like_api_key

    token = _bearer_token_from_context(ctx)
    if not token:
        raise McpAuthError(
            "No credentials. Set REASONER_API_KEY in the server environment "
            "(stdio transport), or send Authorization: Bearer <key> (HTTP transport)."
        )
    # The request throttles provider token checks per address, as over HTTP: without
    # it, forged tokens rotated against /mcp each queued a provider call. stdio has
    # no request and one local caller, so it is not throttled.
    from fastapi import HTTPException

    try:
        user = await _resolve_auth_token(token, _http_request(ctx))
    except HTTPException as exc:
        if exc.status_code == 429:
            # MCP has no headers: carry HTTP's Retry-After in the message.
            wait = (exc.headers or {}).get("Retry-After")
            message = f"{exc.detail}; retry after {wait}s" if wait else str(exc.detail)
            raise McpAuthError(message) from exc
        raise McpAuthError("Invalid or expired API key") from exc
    except Exception as exc:
        raise McpAuthError("Invalid or expired API key") from exc
    if not looks_like_api_key(token):
        # Same deleted-account refusal as HTTP: a JWT outlives the deletion.
        try:
            await _ensure_user_in_db(user)
        except HTTPException as exc:
            raise McpAuthError(str(exc.detail)) from exc
    granted = getattr(user, "scopes", set())
    # Every non-JWT credential is a key (rsn_), so scopes bind all of them.
    if scope and not _looks_like_jwt(token) and not key_allows(granted, scope):
        raise McpAuthError(f"API key lacks the '{scope}' scope")
    return user


__all__ = ["McpAuthError", "resolve_caller"]
