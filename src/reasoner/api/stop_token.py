"""Stop tokens for anonymous runs.

An anonymous run has no account to check a stop against, so anyone who knew
its id could cancel it through /api/stop. Each anonymous run now gets a random
token, sent only to its caller on the SSE stream. The run store keeps the
token's hash as the run's owner, and /api/stop accepts that token, in the
``X-Stop-Token`` header, in place of an account.
"""

from __future__ import annotations

import hashlib
import hmac
import secrets

# User ids are UUIDs, so this prefix never collides with a signed-in owner.
ANON_OWNER_PREFIX = "anon-stop:"


def _owner_for(token: str) -> str:
    return ANON_OWNER_PREFIX + hashlib.sha256(token.encode()).hexdigest()


def new_anonymous_owner() -> tuple[str, str]:
    """A fresh ``(token, owner)`` pair. Only the owner is stored."""
    token = secrets.token_urlsafe(32)
    return token, _owner_for(token)


def is_anonymous_owner(owner: str | None) -> bool:
    return owner is not None and owner.startswith(ANON_OWNER_PREFIX)


def stop_token_matches(owner: str, token: str | None) -> bool:
    """Whether ``token`` is the one this anonymous run was started with."""
    if not token or not is_anonymous_owner(owner):
        return False
    return hmac.compare_digest(owner, _owner_for(token))
