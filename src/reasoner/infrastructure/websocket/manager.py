"""
WebSocket Integration for Real-time Event Streaming

Provides real-time updates to clients via WebSocket connections.
Supports:
- Pipeline progress streaming
- Event notifications
- Widget result streaming
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import time
import uuid
from collections import OrderedDict, deque
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from enum import StrEnum
from typing import Any

from fastapi import WebSocket, WebSocketDisconnect
from starlette.websockets import WebSocketState

from reasoner.core.constants import (
    WS_MAX_REPLAY_BUFFERS,
    WS_MAX_REPLAY_BYTES,
    WS_REPLAY_TTL_SECONDS,
)
from reasoner.core.state_machine import Machine
from reasoner.utils.json_safe import JSONDepthExceededError, safe_json_loads

try:
    from reasoner.metrics import REASONER_WEBSOCKET_CONNECTIONS
    _METRICS_AVAILABLE = True
except Exception:
    _METRICS_AVAILABLE = False

logger = logging.getLogger(__name__)


WS_BRIDGE_CHANNEL = "reasoner:ws:events"
# A stalled client must not hold its send lock (or the heartbeat) indefinitely.
WS_SEND_TIMEOUT_S = 5.0


_TERMINAL_EVENT_TYPES = frozenset({"done", "cancelled"})


_RUN_OPENING_TYPES = frozenset({"connecting", "start"})


def _is_start_frame(message: WebSocketMessage) -> bool:
    """A frame that opens a run: `connecting` (before preflight) or `start`."""
    return (
        message.type == "event"
        and isinstance(message.data, dict)
        and message.data.get("type") in _RUN_OPENING_TYPES
    )


class ReplayState(StrEnum):
    """Lifecycle of one pipeline's replay buffer."""

    OPEN = "open"
    COMPLETE = "complete"  # absorbing: a finished run takes no more events
    EVICTED = "evicted"


WS_REPLAY = Machine(
    "ws_replay",
    {
        ReplayState.OPEN: {ReplayState.COMPLETE, ReplayState.EVICTED},
        ReplayState.COMPLETE: {ReplayState.EVICTED},
        ReplayState.EVICTED: set(),
    },
    initial=ReplayState.OPEN,
)


@dataclass
class WebSocketMessage:
    """WebSocket message structure."""
    type: str  # 'event', 'progress', 'complete', 'error'
    data: dict[str, Any]
    pipeline_id: str | None = None

    def to_json(self) -> str:
        """Serialize to JSON."""
        return json.dumps({
            'type': self.type,
            'data': self.data,
            'pipeline_id': self.pipeline_id,
        })

    def size(self) -> int:
        """Approximate serialized size, for the replay buffers' memory cap."""
        return len(json.dumps(self.data, default=str))


@dataclass(frozen=True)
class WebSocketSession:
    """Resolved identity of one connection attempt, established before
    ``accept()`` by ``api/routes/websocket.py`` (ticket redemption + Origin
    check) and handed to ``websocket_endpoint`` as plain arguments.

    Not stored as the connection_metadata value itself -- that stays a
    plain dict (existing tests construct it directly, e.g.
    ``manager.connect(ws, "conn-1", metadata={"user_id": "user-b"})``) --
    this exists to give the connect-time auth resolution a typed shape
    instead of an ad-hoc tuple of arguments.
    """
    user_id: str | None
    origin: str | None
    connection_id: str
    issued_at: float


class WebSocketManager:
    """
    Manages WebSocket connections and broadcasting.
    
    Features:
    - Connection management
    - Targeted broadcasting (by pipeline_id)
    - Automatic reconnection support
    - Heartbeat/ping-pong
    """

    def __init__(self, max_connections: int = 5000, max_replay_events: int = 100):
        # Active connections: {connection_id: websocket}
        self.active_connections: dict[str, WebSocket] = {}

        # Subscriptions: {pipeline_id: set[connection_id]}
        self.subscriptions: dict[str, set[str]] = {}

        # Connection metadata: {connection_id: metadata}
        self.connection_metadata: dict[str, dict[str, Any]] = {}

        # Replay buffer: {pipeline_id: deque[WebSocketMessage]}
        # Oldest-touched first. Popped on the last unsubscribe used to be the
        # only cleanup, so a run nobody ever subscribed to (every SSE-only run)
        # kept its buffer for the life of the process.
        self._replay_buffers: OrderedDict[str, deque[WebSocketMessage]] = OrderedDict()
        self._replay_touched: dict[str, float] = {}
        # Approximate size of each buffer, and of all of them together.
        self._replay_sizes: dict[str, int] = {}
        self._replay_bytes: int = 0
        # Per-buffer lifecycle; an id with no buffer has no entry (evicted).
        self._replay_state: dict[str, ReplayState] = {}
        #: Events refused because their run had already completed.
        self.dropped_after_complete: int = 0

        # Background task for heartbeats

        # Global lock for state mutations
        self._lock: asyncio.Lock = asyncio.Lock()

        # Per-connection locks to reduce contention on broadcast/send
        self._connection_locks: dict[str, asyncio.Lock] = {}

        # Connection cap to prevent FD exhaustion
        self._max_connections: int = max_connections

        # Max events to retain per pipeline for replay
        self._max_replay_events: int = max_replay_events

        # Cross-worker bridge (Valkey pub/sub); off until start_bridge().
        self._worker_id: str = uuid.uuid4().hex
        self._bridge_enabled: bool = False
        self._bridge_task: asyncio.Task | None = None

    async def connect(
        self,
        websocket: WebSocket,
        connection_id: str,
        metadata: dict[str, Any] | None = None,
        subprotocol: str | None = None,
    ) -> bool:
        """Accept and register new WebSocket connection; False when refused at the limit.

        ``subprotocol`` is echoed back on ``accept()`` when the client
        negotiated one (the WS ticket travels via Sec-WebSocket-Protocol —
        see api/routes/websocket.py) so the browser's ``WebSocket.protocol``
        reflects what the server actually honored.
        """
        async with self._lock:
            if len(self.active_connections) >= self._max_connections:
                await websocket.close(code=1008, reason="Connection limit reached")
                return False
            self.active_connections[connection_id] = websocket
            self.connection_metadata[connection_id] = metadata or {}
            # Created here, never on send: a send racing disconnect() re-created
            # the lock after its cleanup and leaked it.
            self._connection_locks[connection_id] = asyncio.Lock()
            if _METRICS_AVAILABLE:
                REASONER_WEBSOCKET_CONNECTIONS.set(len(self.active_connections))

        try:
            await websocket.accept(subprotocol=subprotocol)
        except BaseException:
            # A failed handshake left its entry counting toward the connection cap.
            self.disconnect(connection_id)
            raise

        logger.info(f"WebSocket connected: {connection_id}")

        # Send welcome message outside the lock to avoid deadlock
        # if send_to_connection also tries to acquire the lock.
        # A failed welcome already dropped the connection: report that, so the
        # endpoint does not read from a socket that is being closed.
        return await self.send_to_connection(
            connection_id,
            WebSocketMessage(
                type='connected',
                data={'connection_id': connection_id},
            ),
        )

    def disconnect(self, connection_id: str) -> None:
        """Remove disconnected connection."""
        # asyncio.Lock is not re-entrant, so if this is called from a
        # coroutine that already holds the lock we must not block.
        # In practice all callers run inside the event loop, so we can
        # safely acquire the lock here.
        async def _do_disconnect():
            async with self._lock:
                if connection_id in self.active_connections:
                    del self.active_connections[connection_id]

                # Remove from all subscriptions
                for pipeline_id in list(self.subscriptions.keys()):
                    if connection_id in self.subscriptions[pipeline_id]:
                        self.subscriptions[pipeline_id].discard(connection_id)
                        # Clean up empty subscriptions and their replay buffers
                        if not self.subscriptions[pipeline_id]:
                            del self.subscriptions[pipeline_id]
                            self._drop_replay_locked(pipeline_id)

                if connection_id in self.connection_metadata:
                    del self.connection_metadata[connection_id]

                # Clean up per-connection lock
                self._connection_locks.pop(connection_id, None)

            if _METRICS_AVAILABLE:
                REASONER_WEBSOCKET_CONNECTIONS.set(len(self.active_connections))

            logger.info(f"WebSocket disconnected: {connection_id}")

        # Schedule the async cleanup on the running loop.
        try:
            loop = asyncio.get_running_loop()
            task = loop.create_task(_do_disconnect())
            task.add_done_callback(
                lambda t: logger.error("WS disconnect cleanup failed: %s", t.exception())
                if not t.cancelled() and t.exception()
                else None
            )
        except RuntimeError:
            # No running loop (should not happen in production)
            logger.warning(f"No event loop available to disconnect {connection_id}")

    async def subscribe(self, connection_id: str, pipeline_id: str) -> None:
        """Subscribe connection to pipeline updates.
        
        Replays buffered events for this pipeline so late-joining clients
        don't miss progress that happened before they connected.
        """
        conn_lock = self._connection_locks.get(connection_id)
        if conn_lock is None:  # never connected, or already gone
            return
        # Held across the replay: a live event for this pipeline is sent under the
        # same lock, so it cannot overtake the older events being replayed.
        # Order is conn_lock then self._lock; nothing takes them the other way.
        async with conn_lock:
            async with self._lock:
                # Gone while this waited for a stalled send: its cleanup has already
                # run, so an id added now would pin the replay buffer for good.
                if connection_id not in self.active_connections:
                    return
                self.subscriptions.setdefault(pipeline_id, set()).add(connection_id)
                buffer = list(self._replay_buffers.get(pipeline_id, []))
                websocket = self.active_connections.get(connection_id)

            if websocket is not None and websocket.client_state != WebSocketState.CONNECTED:
                self.disconnect(connection_id)  # as send_to_connection does
            elif websocket is not None:
                for msg in buffer:
                    if not await self._send_locked(connection_id, websocket, msg):
                        break

        logger.info(f"Connection {connection_id} subscribed to pipeline {pipeline_id}")

    async def unsubscribe(self, connection_id: str, pipeline_id: str) -> None:
        """Unsubscribe connection from pipeline updates."""
        async with self._lock:
            subscribers = self.subscriptions.get(pipeline_id)
            if subscribers is not None:
                subscribers.discard(connection_id)
                # An empty set kept the buffer from idle eviction forever.
                if not subscribers:
                    del self.subscriptions[pipeline_id]

    def _drop_replay_locked(self, pipeline_id: str) -> None:
        state = self._replay_state.pop(pipeline_id, None)
        if state is not None:
            WS_REPLAY.move(state, ReplayState.EVICTED)
        self._replay_buffers.pop(pipeline_id, None)
        self._replay_touched.pop(pipeline_id, None)
        self._replay_bytes -= self._replay_sizes.pop(pipeline_id, 0)

    def _evict_replay_buffers_locked(self) -> None:
        """Drop buffers past the cap, and idle ones no one is subscribed to."""
        now = time.monotonic()
        while self._replay_buffers:
            oldest = next(iter(self._replay_buffers))
            idle = now - self._replay_touched.get(oldest, now) > WS_REPLAY_TTL_SECONDS
            over_cap = (
                len(self._replay_buffers) > WS_MAX_REPLAY_BUFFERS
                or self._replay_bytes > WS_MAX_REPLAY_BYTES
            )
            if not over_cap and not (idle and oldest not in self.subscriptions):
                break
            self._drop_replay_locked(oldest)

    async def broadcast_to_pipeline(
        self,
        pipeline_id: str,
        message: WebSocketMessage,
        *,
        _from_bridge: bool = False,
    ) -> None:
        """Broadcast message to all subscribers of a pipeline.

        Delivers to this worker's subscribers, then (unless the message came
        from the bridge) publishes it so other workers deliver to theirs.
        """
        await self._deliver_local(pipeline_id, message, from_bridge=_from_bridge)
        if self._bridge_enabled and not _from_bridge:
            await self._publish(pipeline_id, message)

    async def _publish(self, pipeline_id: str, message: WebSocketMessage) -> None:
        from reasoner.infrastructure.valkey.client import get_valkey_pool

        try:
            await get_valkey_pool().publish(
                WS_BRIDGE_CHANNEL,
                json.dumps(
                    {
                        "origin": self._worker_id,
                        "pipeline_id": pipeline_id,
                        "type": message.type,
                        "data": message.data,
                    }
                ),
            )
        except Exception as e:
            logger.warning("WS bridge publish failed; local delivery only: %s", e)

    async def _bridge_loop(self) -> None:
        import valkey.asyncio as aioredis

        url = os.environ.get("VALKEY_URL") or os.environ["REDIS_URL"]
        # Own client: the shared pool's 2s socket_timeout would kill an idle listen().
        # One client for the loop; each retry used to build a new one and leak the
        # old pubsub connection (audit 8 WS5-13).
        client = aioredis.from_url(url, decode_responses=True)
        delay = 1.0
        try:
            while True:
                pubsub = client.pubsub()
                try:
                    await pubsub.subscribe(WS_BRIDGE_CHANNEL)
                    async for raw in pubsub.listen():
                        if raw.get("type") != "message":
                            continue
                        delay = 1.0  # the connection works; next drop retries fast
                        try:
                            body = json.loads(raw["data"])
                            if body["origin"] == self._worker_id:
                                continue  # already delivered locally
                            await self.broadcast_to_pipeline(
                                body["pipeline_id"],
                                WebSocketMessage(
                                    type=body["type"],
                                    data=body["data"],
                                    pipeline_id=body["pipeline_id"],
                                ),
                                _from_bridge=True,
                            )
                        except Exception as e:
                            logger.warning("WS bridge dropped a bad message: %s", e)
                    # listen() can end without raising (server closed the socket);
                    # that used to resubscribe at once, in a tight loop.
                    logger.warning("WS bridge subscriber ended; retrying in %.0fs", delay)
                except asyncio.CancelledError:
                    raise
                except Exception as e:
                    logger.warning("WS bridge subscriber lost; retrying in %.0fs: %s", delay, e)
                finally:
                    try:
                        await pubsub.aclose()
                    except Exception as e:  # a dead connection must not end the loop
                        logger.warning("WS bridge pubsub close failed: %s", e)
                await asyncio.sleep(delay)
                delay = min(delay * 2, 30.0)
        finally:
            await client.aclose()

    def start_bridge(self) -> None:
        """Start cross-worker fan-out; no-op without a configured Valkey/Redis."""
        if self._bridge_task is not None:
            return
        if not (os.environ.get("VALKEY_URL") or os.environ.get("REDIS_URL")):
            return
        self._bridge_enabled = True
        self._bridge_task = asyncio.create_task(self._bridge_loop())

    async def stop_bridge(self) -> None:
        """Stop cross-worker fan-out; the loop closes its pubsub and client on cancel."""
        task, self._bridge_task = self._bridge_task, None
        self._bridge_enabled = False
        if task is None:
            return
        task.cancel()
        result = (await asyncio.gather(task, return_exceptions=True))[0]
        if isinstance(result, Exception):
            logger.warning("WS bridge ended with an error: %s", result)

    async def _deliver_local(
        self, pipeline_id: str, message: WebSocketMessage, *, from_bridge: bool = False
    ) -> None:
        async with self._lock:
            # Every worker hears every run; only the one with a subscriber needs it.
            # shortcut: a late subscriber on another worker gets live events but no
            # replay; upgrade by replaying from the event store on subscribe.
            if from_bridge and pipeline_id not in self.subscriptions:
                return
            # SSE runs never send "complete"; their terminal event is done/cancelled.
            run_ended = (
                message.type == "event"
                and isinstance(message.data, dict)
                and message.data.get("type") in _TERMINAL_EVENT_TYPES
            )
            if run_ended and pipeline_id not in self.subscriptions:
                self._drop_replay_locked(pipeline_id)
                return
            terminal = run_ended or message.type == "complete"
            state = self._replay_state.get(pipeline_id, ReplayState.OPEN)
            if state is ReplayState.COMPLETE and _is_start_frame(message):
                # A new run on the same id (a resume reuses it): the finished
                # run's buffer must not swallow it.
                self._drop_replay_locked(pipeline_id)
                state = ReplayState.OPEN
            if state is ReplayState.COMPLETE:
                # A late event must not append to a finished run's buffer: a
                # subscriber would replay it after the 'complete' it already saw.
                self.dropped_after_complete += 1
                logger.warning("WS event %r for completed pipeline %s dropped",
                               message.type, pipeline_id)
                return
            # Buffer event for late-joining subscribers
            if pipeline_id not in self._replay_buffers:
                self._replay_buffers[pipeline_id] = deque(maxlen=self._max_replay_events)
            if terminal:
                state = WS_REPLAY.move(state, ReplayState.COMPLETE)
            self._replay_state[pipeline_id] = state
            buffer = self._replay_buffers[pipeline_id]
            grown = message.size() - (buffer[0].size() if len(buffer) == buffer.maxlen else 0)
            buffer.append(message)
            self._replay_sizes[pipeline_id] = self._replay_sizes.get(pipeline_id, 0) + grown
            self._replay_bytes += grown
            self._replay_buffers.move_to_end(pipeline_id)
            self._replay_touched[pipeline_id] = time.monotonic()
            self._evict_replay_buffers_locked()

            if pipeline_id not in self.subscriptions:
                return
            connection_ids = list(self.subscriptions[pipeline_id])

        async def _send(connection_id: str) -> None:
            try:
                await self.send_to_connection(connection_id, message)
            except Exception as e:
                logger.error(f"Failed to send to {connection_id}: {e}")
                self.disconnect(connection_id)

        # Concurrent: a subscriber whose lock is held (replay, a slow send) must
        # not delay the others. The broadcast still ends after every send, so a
        # caller's next broadcast reaches each connection after this one.
        await asyncio.gather(*(_send(cid) for cid in connection_ids))

    async def send_to_connection(
        self,
        connection_id: str,
        message: WebSocketMessage,
    ) -> bool:
        """Send message to specific connection; False when it was not delivered."""
        async with self._lock:
            if connection_id not in self.active_connections:
                return False
            websocket = self.active_connections[connection_id]

            if websocket.client_state != WebSocketState.CONNECTED:
                pass
            else:
                pass

        if websocket.client_state != WebSocketState.CONNECTED:
            self.disconnect(connection_id)
            return False

        # Use per-connection lock for the actual send
        conn_lock = self._connection_locks.get(connection_id)
        if conn_lock is None:  # disconnected meanwhile
            return False
        async with conn_lock:
            return await self._send_locked(connection_id, websocket, message)

    async def _send_locked(
        self, connection_id: str, websocket: WebSocket, message: WebSocketMessage
    ) -> bool:
        """Send with the connection's lock already held by the caller."""
        try:
            await asyncio.wait_for(websocket.send_text(message.to_json()), WS_SEND_TIMEOUT_S)
        except Exception as e:
            logger.error(f"Send error to {connection_id}: {e}")
            self.disconnect(connection_id)
            # A timed-out client is still attached: dropped but left open, it sat
            # on a socket that would never carry another message. Closed in the
            # background, so a broadcast does not wait on it twice. Any other
            # error means the peer is already gone and a close would only fail.
            if isinstance(e, TimeoutError):
                asyncio.get_running_loop().create_task(
                    self._close_timed_out(connection_id, websocket)
                )
            return False
        return True

    @staticmethod
    async def _close_timed_out(connection_id: str, websocket: WebSocket) -> None:
        try:
            await asyncio.wait_for(websocket.close(code=1011), WS_SEND_TIMEOUT_S)
        except Exception as exc:
            logger.warning("WS close after send timeout failed for %s: %s", connection_id, exc)

    async def broadcast_event(
        self,
        event: dict[str, Any],
        pipeline_id: str,
    ) -> None:
        """Broadcast domain event to pipeline subscribers."""
        message = WebSocketMessage(
            type='event',
            data=event,
            pipeline_id=pipeline_id,
        )
        await self.broadcast_to_pipeline(pipeline_id, message)


    def get_connection_count(self) -> int:
        """Get number of active connections."""
        return len(self.active_connections)

    def get_subscriber_count(self, pipeline_id: str) -> int:
        """Get number of subscribers for a pipeline."""
        return len(self.subscriptions.get(pipeline_id, set()))


# ─────────────────────────────────────────────────────────────────────
# GLOBAL MANAGER
# ─────────────────────────────────────────────────────────────────────

_ws_manager: WebSocketManager | None = None


def get_websocket_manager() -> WebSocketManager:
    """Get or create WebSocket manager."""
    global _ws_manager
    if _ws_manager is None:
        _ws_manager = WebSocketManager()
    return _ws_manager


async def _authorized_for_pipeline(pipeline_id: str, user_id: str | None) -> bool:
    """Fail-closed ownership check shared by the initial connect and the
    dynamic 'subscribe' message path.

    A lookup failure (DB error) denies, same as an unknown pipeline (no
    record) — this function must never let a storage error read as
    "unowned, so allow". See core/ports/pipeline_ownership_port.py.
    """
    from reasoner.core.ports.pipeline_ownership_port import is_authorized
    from reasoner.infrastructure.persistence.pipeline_ownership_repo import (
        ensure_pipeline_ownership_backfilled,
        get_pipeline_ownership_repo,
    )

    try:
        await ensure_pipeline_ownership_backfilled()
        record = await get_pipeline_ownership_repo().get_owner(pipeline_id)
    except Exception:
        logger.warning(
            "Pipeline ownership lookup failed for %s; denying access (fail closed)",
            pipeline_id,
            exc_info=True,
        )
        return False
    return is_authorized(record, user_id)


# ─────────────────────────────────────────────────────────────────────
# FASTAPI WEBSOCKET ENDPOINT
# ─────────────────────────────────────────────────────────────────────

async def websocket_endpoint(
    websocket: WebSocket,
    pipeline_id: str | None = None,
    *,
    user_id: str | None = None,
    origin: str | None = None,
    subprotocol: str | None = None,
    stop_run: Callable[[str], Awaitable[Any]] | None = None,
):
    """
    WebSocket endpoint for real-time updates.

    ``stop_run`` is the api's StopPipelineCommand path. Infrastructure may not
    import the application handlers, so the caller passes it in.

    Authentication happens entirely in the caller (``api/routes/websocket.py``)
    *before* this is invoked: a single-use ticket redeemed via
    ``application/services/ws_ticket.py`` and an Origin check via
    ``infrastructure/websocket/ws_security.py``, both run before
    ``WebSocket.accept()`` so an unauthenticated/cross-origin socket is
    never accepted. This function receives the already-resolved identity as
    a plain argument rather than extracting a token itself -- there is no
    query-string ``?token=`` path anymore (security-remediation-plan.md
    Phase 3 item 2).
    """
    manager = get_websocket_manager()

    # Generate connection ID
    import time
    import uuid
    connection_id = str(uuid.uuid4())

    session = WebSocketSession(
        user_id=user_id,
        origin=origin,
        connection_id=connection_id,
        issued_at=time.time(),
    )
    metadata = {
        'pipeline_id': pipeline_id,
        'user_agent': websocket.headers.get('user-agent', ''),
        'user_id': session.user_id,
        'origin': session.origin,
    }

    if not await manager.connect(websocket, connection_id, metadata, subprotocol=subprotocol):
        # Refused at the limit and already closed: subscribing and reading a socket
        # that was never accepted raised, and logged an error per refused client.
        return

    # Subscribe to pipeline if provided
    if pipeline_id:
        if not await _authorized_for_pipeline(pipeline_id, user_id):
            await manager.send_to_connection(
                connection_id,
                WebSocketMessage(
                    type='error',
                    data={'error': 'Not authorized to access this pipeline'},
                ),
            )
            manager.disconnect(connection_id)
            return
        await manager.subscribe(connection_id, pipeline_id)

    try:
        while True:
            # Receive messages from client
            data = await websocket.receive_text()

            try:
                message = safe_json_loads(data, max_depth=50)
                await handle_websocket_message(
                    manager, connection_id, message, stop_run=stop_run
                )
            except (json.JSONDecodeError, JSONDepthExceededError):
                await manager.send_to_connection(
                    connection_id,
                    WebSocketMessage(
                        type='error',
                        data={'error': 'Invalid JSON'},
                    ),
                )

    except WebSocketDisconnect:
        manager.disconnect(connection_id)
    except Exception as e:
        logger.error(f"WebSocket error: {e}")
        manager.disconnect(connection_id)


async def handle_websocket_message(
    manager: WebSocketManager,
    connection_id: str,
    message: dict[str, Any],
    stop_run: Callable[[str], Awaitable[Any]] | None = None,
) -> None:
    """Handle incoming WebSocket message."""
    msg_type = message.get('type')

    if msg_type == 'subscribe':
        pipeline_id = message.get('pipeline_id')
        if pipeline_id:
            # Enforce pipeline ownership on dynamic subscribe
            metadata = manager.connection_metadata.get(connection_id, {})
            user_id = metadata.get('user_id')
            if not await _authorized_for_pipeline(pipeline_id, user_id):
                await manager.send_to_connection(
                    connection_id,
                    WebSocketMessage(
                        type='error',
                        data={'error': 'Not authorized to access this pipeline'},
                    ),
                )
                return
            await manager.subscribe(connection_id, pipeline_id)
            await manager.send_to_connection(
                connection_id,
                WebSocketMessage(
                    type='subscribed',
                    data={'pipeline_id': pipeline_id},
                ),
            )

    elif msg_type == 'unsubscribe':
        pipeline_id = message.get('pipeline_id')
        if pipeline_id:
            await manager.unsubscribe(connection_id, pipeline_id)

    elif msg_type == 'stop':
        pipeline_id = message.get('pipeline_id')
        if pipeline_id:
            # Same ownership rule as 'subscribe' and HTTP /api/stop: naming a
            # run id is not enough to cancel someone else's billed run.
            metadata = manager.connection_metadata.get(connection_id, {})
            if not await _authorized_for_pipeline(pipeline_id, metadata.get('user_id')):
                await manager.send_to_connection(
                    connection_id,
                    WebSocketMessage(
                        type='error',
                        data={'error': 'Not authorized to access this pipeline'},
                    ),
                )
                return
            if stop_run is None:
                # No api caller (a bare test): cancel without the command.
                from reasoner.infrastructure.redis.run_state import _run_state_manager as _run_store
                await _run_store.request_cancel(pipeline_id)
            else:
                await stop_run(pipeline_id)
            await manager.send_to_connection(
                connection_id,
                WebSocketMessage(
                    type='stopped',
                    data={'pipeline_id': pipeline_id},
                ),
            )

    elif msg_type == 'ping':
        await manager.send_to_connection(
            connection_id,
            WebSocketMessage(type='pong', data={}),
        )


# ─────────────────────────────────────────────────────────────────────
# EVENT BUS INTEGRATION
# ─────────────────────────────────────────────────────────────────────

async def setup_event_bus_integration() -> None:
    """Subscribe WebSocket manager to event bus."""
    from reasoner.application.event_bus import handle_all_events
    from reasoner.core.events.domain_events import DomainEvent

    manager = get_websocket_manager()
    manager.start_bridge()

    @handle_all_events()
    async def broadcast_to_websocket(event: DomainEvent):
        """Broadcast all events to WebSocket subscribers."""
        # Extract pipeline_id from event
        pipeline_id = event.aggregate_id

        # Convert event to dict
        event_data = {
            'event_type': event.event_type.value,
            'aggregate_id': event.aggregate_id,
            'version': event.version,
            'timestamp': event.timestamp,
        }

        # Add event-specific data
        from reasoner.core.events.domain_events import (
            PhaseCompleted,
            PipelineCompleted,
        )

        if isinstance(event, PhaseCompleted):
            event_data['phase'] = event.phase_name
            # SECURITY: Do not expose model IDs via WebSocket broadcasts
            event_data['tokens'] = event.tokens
        elif isinstance(event, PipelineCompleted):
            event_data['total_tokens'] = event.total_tokens
            event_data['duration'] = event.total_duration_seconds

        await manager.broadcast_event(event_data, pipeline_id)
