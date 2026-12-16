"""Token-cache writes made by the running phase attempt.

A phase that raises on a reply (an empty thesis, unparseable JSON) has already
cached that reply. The error retry bypasses the cache, but a later run with the
same prompt would replay the bad reply first and pay for a retry every time.
The runner opens a scope per attempt; the executor records how to undo each
write; an attempt that raises takes its writes back.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from contextvars import ContextVar, Token

logger = logging.getLogger(__name__)

Undo = Callable[[], Awaitable[None]]

_writes: ContextVar[list[Undo] | None] = ContextVar("phase_cache_writes", default=None)


def begin() -> Token[list[Undo] | None]:
    return _writes.set([])


def record(undo: Undo) -> None:
    """No-op outside a phase attempt."""
    writes = _writes.get()
    if writes is not None:
        writes.append(undo)


async def discard() -> None:
    """Undo this attempt's writes. A failed undo leaves that entry to its TTL."""
    writes = _writes.get()
    while writes:
        try:
            await writes.pop()()
        except Exception as exc:
            logger.warning("Could not evict a failed attempt's cache entry: %s", exc)


def end(token: Token[list[Undo] | None]) -> None:
    """Close the scope; writes kept by a nested phase belong to the enclosing one."""
    writes = _writes.get() or []
    _writes.reset(token)
    enclosing = _writes.get()
    if enclosing is not None:
        enclosing.extend(writes)
