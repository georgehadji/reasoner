"""Port: ask a running pipeline to stop.

``StopPipelineCommandHandler`` used to reach ``reasoner.api._run_store``, an
application -> api edge (audit 8, WS1-9). ``infrastructure/redis/run_state``
fills this hook when it is imported, the ``metrics_port`` pattern: every
process that can run a pipeline imports it.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any

#: ``run_id -> awaitable``; the run stops at its next cancellation check.
RunCanceller = Callable[[str], Awaitable[Any]]
_RUN_CANCELLER: RunCanceller | None = None


def set_run_canceller(canceller: RunCanceller | None) -> None:
    """Inject the cancellation adapter. Accepts None so a test can reset."""
    global _RUN_CANCELLER
    _RUN_CANCELLER = canceller


async def request_cancel(run_id: str) -> None:
    if _RUN_CANCELLER is None:
        raise RuntimeError(
            "Run canceller not injected; import "
            "reasoner.infrastructure.redis.run_state at startup."
        )
    await _RUN_CANCELLER(run_id)
