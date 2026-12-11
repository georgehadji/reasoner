"""
Auth Port — Abstract interface for authentication providers.

The domain and application layers depend ONLY on this protocol.
Concrete adapters (Supabase, Auth0, local JWT) implement this interface.
"""

from __future__ import annotations

from typing import Protocol

from reasoner.domain.saas import User


class AuthPort(Protocol):
    """Port for user authentication."""

    async def authenticate(self, token: str) -> User:
        """
        Validate a bearer token and return the canonical User entity.

        Raises:
            AuthenticationError: If token is invalid, expired, or malformed.
        """
        ...

    def answers_locally(self, token: str) -> bool:
        """True when ``authenticate(token)`` would answer without a network call.

        The API throttles, per client address, only the tokens this returns False
        for, so a caller rotating forged tokens cannot queue a provider call each.
        """
        ...

    async def delete_identity(self, user_id: str) -> None:
        """
        Delete the provider's identity for *user_id*, so its tokens stop working.

        Called by account deletion. Deleting an identity that is already gone
        succeeds. Raises on any other provider failure.
        """
        ...
