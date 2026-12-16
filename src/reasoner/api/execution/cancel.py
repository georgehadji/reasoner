"""Cancellation and WS broadcast wiring for streaming."""

import asyncio

from reasoner.api.sse_utils import _broadcast_ws

# Bounded: a stalled subscriber already times out its own send (WS_SEND_TIMEOUT_S).
_DRAIN_TIMEOUT_S = 1.0


class StreamingConnectionContext:
    def __init__(self, run_id: str):
        self.run_id = run_id
        self._run_tasks: set[asyncio.Task] = set()

    def tracked_broadcast(self, payload: dict) -> None:
        coro = _broadcast_ws(self.run_id, payload, _tasks=self._run_tasks)
        task = asyncio.create_task(coro)
        self._run_tasks.add(task)
        task.add_done_callback(self._run_tasks.discard)

    async def cleanup(self) -> None:
        # The terminal frame (done, cancelled, error) is broadcast just before
        # teardown; cancelling at once dropped it before it reached a subscriber.
        try:
            if self._run_tasks:
                await asyncio.wait(set(self._run_tasks), timeout=_DRAIN_TIMEOUT_S)
        finally:
            # Also when this task is cancelled during the drain.
            for t in list(self._run_tasks):
                if not t.done():
                    t.cancel()
            if self._run_tasks:
                await asyncio.gather(*self._run_tasks, return_exceptions=True)
