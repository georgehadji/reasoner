"""Ports for ACR Phase 6 online learning: posterior storage and the learner.

Implemented by:
  - infrastructure.learning.posterior_store.SQLitePosteriorStore (PosteriorStorePort)
  - infrastructure.learning.online_learner.OnlineLearner (OnlineLearningPort)

The application layer depends on these ports, never on the concretes. The
learner is injected by the composition root (``reasoner/bootstrap.py``) only
when ``ACR_ENABLED`` and ``ACR_LEARNING_ENABLED`` are both true, so
``get_online_learning_port()`` returning None is the normal, default state.
See docs/plans/acr-implementation-plan.md §6.6.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any, Protocol, runtime_checkable

from reasoner.domain.telemetry import LLMCallTelemetry

# (model_id, role) -> (successes, failures, observations). Alpha and beta of the
# Beta posterior are successes + 1 and failures + 1.
PosteriorTable = dict[tuple[str, str], tuple[float, float, int]]


@runtime_checkable
class PosteriorStorePort(Protocol):
    """Shared storage for Beta posteriors, one row per (model, role) arm."""

    async def apply(self, observations: Sequence[tuple[str, str, float]]) -> None:
        """Add (model_id, role, reward) observations as atomic increments.

        Increments, not writes: two workers applying at once must both count.
        """
        ...

    async def load_all(self) -> PosteriorTable:
        """Every stored arm."""
        ...


@runtime_checkable
class OnlineLearningPort(Protocol):
    """The online learner as the application layer sees it."""

    async def observe(self, events: Sequence[LLMCallTelemetry]) -> int:
        """Turn finished-run events into rewards and update posteriors.

        Returns the number of events applied. Never raises.
        """
        ...

    async def suggest(self, role: str, candidates: Sequence[str]) -> str | None:
        """Thompson-sample one candidate for ``role``, or None to abstain."""
        ...

    def stats(self) -> dict[str, Any]:
        """Observability summary, including ``store_degraded``."""
        ...


_ONLINE_LEARNING_PORT: OnlineLearningPort | None = None


def set_online_learning_port(port: OnlineLearningPort | None) -> None:
    """Inject the learner. Called once at startup; None restores the default."""
    global _ONLINE_LEARNING_PORT
    _ONLINE_LEARNING_PORT = port


def get_online_learning_port() -> OnlineLearningPort | None:
    """The injected learner, or None when learning is off (the default)."""
    return _ONLINE_LEARNING_PORT


__all__ = [
    "OnlineLearningPort",
    "PosteriorStorePort",
    "PosteriorTable",
    "get_online_learning_port",
    "set_online_learning_port",
]
