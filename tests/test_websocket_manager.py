"""
Regression tests for BUG-002: WebSocketManager must protect mutable state
with an asyncio.Lock to prevent race conditions on concurrent connect,
disconnect, subscribe, and broadcast operations.
"""

import asyncio
from unittest.mock import AsyncMock

import pytest
from starlette.websockets import WebSocketState

from reasoner.infrastructure.websocket.manager import (
    WebSocketManager,
    WebSocketMessage,
)


class FakeWebSocket:
    """Minimal mock that satisfies the methods we use."""
    def __init__(self):
        self.client_state = WebSocketState.CONNECTED
        self.accept = AsyncMock()
        self.send_text = AsyncMock()
        self.send_json = AsyncMock()


async def _call_endpoint(ws_module, ws):
    await ws_module.websocket_endpoint(ws, None, user_id="u1", origin="o")


async def _settle():
    for _ in range(3):  # disconnect() schedules its cleanup as a task
        await asyncio.sleep(0)


class TestConnectionCleanup:
    """Defect audit 2026-12-11, D14 and D15."""

    @pytest.mark.asyncio
    async def test_a_failed_handshake_does_not_hold_a_slot(self):
        manager = WebSocketManager()
        ws = FakeWebSocket()
        ws.accept = AsyncMock(side_effect=RuntimeError("handshake failed"))
        with pytest.raises(RuntimeError):
            await manager.connect(ws, "conn-x")
        await _settle()
        assert manager.get_connection_count() == 0
        assert "conn-x" not in manager._connection_locks

    @pytest.mark.asyncio
    async def test_a_send_timeout_closes_the_socket(self):
        manager = WebSocketManager()
        ws = FakeWebSocket()
        ws.close = AsyncMock()
        await manager.connect(ws, "conn-y")
        ws.send_text = AsyncMock(side_effect=TimeoutError())
        await manager.send_to_connection("conn-y", WebSocketMessage(type="ping", data={}))
        await _settle()
        ws.close.assert_awaited_once()
        assert manager.get_connection_count() == 0
        assert "conn-y" not in manager._connection_locks

    @pytest.mark.asyncio
    async def test_a_hung_close_does_not_hold_up_the_send(self):
        """The close runs in the background: a broadcast loop must not wait on it."""
        manager = WebSocketManager()
        ws = FakeWebSocket()
        never = asyncio.Event()

        async def _hang(**k):
            await never.wait()

        ws.close = AsyncMock(side_effect=_hang)
        await manager.connect(ws, "conn-h")
        ws.send_text = AsyncMock(side_effect=TimeoutError())
        await asyncio.wait_for(
            manager.send_to_connection("conn-h", WebSocketMessage(type="ping", data={})), 1
        )
        await _settle()
        ws.close.assert_called_once()
        never.set()
        await _settle()

    @pytest.mark.asyncio
    async def test_connect_reports_a_refusal_at_the_limit(self):
        """The endpoint went on to subscribe and read a socket it never accepted."""
        manager = WebSocketManager()
        manager._max_connections = 1
        ws1, ws2 = FakeWebSocket(), FakeWebSocket()
        ws2.close = AsyncMock()
        assert await manager.connect(ws1, "conn-1") is True
        assert await manager.connect(ws2, "conn-2") is False
        ws2.accept.assert_not_awaited()
        ws2.close.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_connect_reports_a_failed_welcome(self):
        """A welcome that times out drops the connection; reading on would fail."""
        manager = WebSocketManager()
        ws = FakeWebSocket()
        ws.close = AsyncMock()
        ws.send_text = AsyncMock(side_effect=TimeoutError())
        assert await manager.connect(ws, "conn-w") is False
        await _settle()

    @pytest.mark.asyncio
    async def test_the_endpoint_stops_after_a_refusal(self, monkeypatch):
        from reasoner.infrastructure.websocket import manager as ws_module

        refused = WebSocketManager()
        refused.connect = AsyncMock(return_value=False)
        refused.subscribe = AsyncMock()
        monkeypatch.setattr(ws_module, "get_websocket_manager", lambda: refused)
        ws = FakeWebSocket()
        ws.receive_text = AsyncMock(side_effect=ws_module.WebSocketDisconnect())
        ws.headers = {}
        await _call_endpoint(ws_module, ws)
        ws.receive_text.assert_not_awaited()  # never read a socket it did not accept

    @pytest.mark.asyncio
    async def test_a_gone_client_is_not_closed_again(self):
        manager = WebSocketManager()
        ws = FakeWebSocket()
        ws.close = AsyncMock()
        await manager.connect(ws, "conn-g")
        ws.send_text = AsyncMock(side_effect=RuntimeError("client disconnected"))
        await manager.send_to_connection("conn-g", WebSocketMessage(type="ping", data={}))
        await _settle()
        ws.close.assert_not_called()
        assert manager.get_connection_count() == 0

    @pytest.mark.asyncio
    async def test_a_send_after_disconnect_leaves_no_lock(self):
        manager = WebSocketManager()
        ws = FakeWebSocket()
        await manager.connect(ws, "conn-z")
        manager.disconnect("conn-z")
        await _settle()
        manager.active_connections["conn-z"] = ws  # a send that read it before cleanup
        await manager.send_to_connection("conn-z", WebSocketMessage(type="ping", data={}))
        assert "conn-z" not in manager._connection_locks


class TestWebSocketManagerConcurrency:
    @pytest.mark.asyncio
    async def test_concurrent_connect_and_disconnect(self):
        """Rapid concurrent connect/disconnect should not lose state or crash."""
        manager = WebSocketManager()
        n = 20
        websockets = [FakeWebSocket() for _ in range(n)]

        async def connect_task(idx):
            await manager.connect(websockets[idx], f"conn-{idx}")

        async def disconnect_task(idx):
            manager.disconnect(f"conn-{idx}")

        # Interleave connects and disconnects
        tasks = []
        for i in range(n):
            tasks.append(asyncio.create_task(connect_task(i)))
            tasks.append(asyncio.create_task(disconnect_task(i)))

        await asyncio.gather(*tasks, return_exceptions=True)

        # All connections should be gone
        assert manager.get_connection_count() == 0
        for i in range(n):
            assert manager.get_subscriber_count(f"pipe-{i}") == 0

    @pytest.mark.asyncio
    async def test_concurrent_subscribe_and_broadcast(self):
        """Concurrent subscription mutations during broadcast must not crash."""
        manager = WebSocketManager()
        ws = FakeWebSocket()
        await manager.connect(ws, "conn-0")

        async def subscriber_storm():
            for i in range(50):
                await manager.subscribe("conn-0", f"pipe-{i % 5}")
                await manager.unsubscribe("conn-0", f"pipe-{i % 5}")

        async def broadcaster():
            msg = WebSocketMessage(type="event", data={"x": 1})
            for i in range(50):
                await manager.broadcast_to_pipeline(f"pipe-{i % 5}", msg)

        await asyncio.gather(subscriber_storm(), broadcaster(), return_exceptions=True)

        manager.disconnect("conn-0")
        # disconnect() schedules an async task; yield to let it complete.
        await asyncio.sleep(0.1)
        assert manager.get_connection_count() == 0

    @pytest.mark.asyncio
    async def test_disconnect_from_broadcast_send_error(self):
        """If send fails inside broadcast, disconnect must be safe."""
        manager = WebSocketManager()
        ws = FakeWebSocket()
        ws.send_text.side_effect = RuntimeError("boom")
        await manager.connect(ws, "conn-bad")
        await manager.subscribe("conn-bad", "pipe-1")

        msg = WebSocketMessage(type="event", data={"x": 1})
        # Should not raise despite send_text failing
        await manager.broadcast_to_pipeline("pipe-1", msg)

        # Give the async disconnect task time to run
        await asyncio.sleep(0.05)
        assert manager.get_connection_count() == 0


class TestReplayBufferLifetime:
    @pytest.mark.asyncio
    async def test_bridge_event_without_local_subscriber_is_not_buffered(self):
        manager = WebSocketManager()
        msg = WebSocketMessage(type="event", data={"type": "phase"}, pipeline_id="p1")

        await manager.broadcast_to_pipeline("p1", msg, _from_bridge=True)

        assert "p1" not in manager._replay_buffers

    @pytest.mark.asyncio
    async def test_origin_worker_still_buffers_for_late_subscribers(self):
        manager = WebSocketManager()
        msg = WebSocketMessage(type="event", data={"type": "phase"}, pipeline_id="p1")

        await manager.broadcast_to_pipeline("p1", msg)

        assert len(manager._replay_buffers["p1"]) == 1

    @pytest.mark.asyncio
    async def test_done_event_drops_buffer_when_nobody_is_subscribed(self):
        manager = WebSocketManager()
        for t in ("phase", "done"):
            await manager.broadcast_event({"type": t}, "p1")

        assert "p1" not in manager._replay_buffers


class TestBridgeReconnect:
    """Audit 8 WS5-13: a reconnect closed nothing and built a new client each time."""

    async def test_each_retry_closes_its_pubsub_and_reuses_one_client(self, monkeypatch):
        import valkey.asyncio as aioredis

        from reasoner.infrastructure.websocket import manager as manager_mod

        pubsubs: list[AsyncMock] = []

        def _pubsub():
            ps = AsyncMock()

            async def _listen():
                if len(pubsubs) > 3:
                    raise asyncio.CancelledError
                raise ConnectionError("dropped")
                yield  # pragma: no cover - makes this an async generator

            ps.listen = _listen
            pubsubs.append(ps)
            return ps

        client = AsyncMock()
        client.pubsub = _pubsub
        from_url_calls: list[str] = []

        def _from_url(url, **kwargs):
            from_url_calls.append(url)
            return client

        async def _no_sleep(_seconds):
            return None

        monkeypatch.setenv("VALKEY_URL", "redis://example:6379/0")
        monkeypatch.setattr(aioredis, "from_url", _from_url)
        monkeypatch.setattr(manager_mod.asyncio, "sleep", _no_sleep)

        with pytest.raises(asyncio.CancelledError):
            await WebSocketManager()._bridge_loop()

        assert len(from_url_calls) == 1
        assert len(pubsubs) == 4
        for ps in pubsubs:
            ps.aclose.assert_awaited_once()
        client.aclose.assert_awaited_once()

    async def test_listen_ending_cleanly_backs_off(self, monkeypatch):
        """A listen() that ends without raising must not resubscribe in a tight loop."""
        import valkey.asyncio as aioredis

        from reasoner.infrastructure.websocket import manager as manager_mod

        def _pubsub():
            ps = AsyncMock()

            async def _listen():
                return
                yield  # pragma: no cover - makes this an async generator

            ps.listen = _listen
            return ps

        client = AsyncMock()
        client.pubsub = _pubsub
        sleeps: list[float] = []

        async def _sleep(seconds):
            sleeps.append(seconds)
            if len(sleeps) >= 7:
                raise asyncio.CancelledError

        monkeypatch.setenv("VALKEY_URL", "redis://example:6379/0")
        monkeypatch.setattr(aioredis, "from_url", lambda url, **kw: client)
        monkeypatch.setattr(manager_mod.asyncio, "sleep", _sleep)

        with pytest.raises(asyncio.CancelledError):
            await WebSocketManager()._bridge_loop()

        assert sleeps == [1.0, 2.0, 4.0, 8.0, 16.0, 30.0, 30.0]

    async def test_delivered_message_resets_the_backoff(self, monkeypatch):
        """A connection that delivered a message retries fast after its next drop."""
        import valkey.asyncio as aioredis

        from reasoner.infrastructure.websocket import manager as manager_mod

        connections = 0

        def _pubsub():
            nonlocal connections
            connections += 1
            delivers = connections == 3
            ps = AsyncMock()

            async def _listen():
                if delivers:
                    yield {"type": "message", "data": "{}"}  # dropped as bad, still a delivery

            ps.listen = _listen
            return ps

        client = AsyncMock()
        client.pubsub = _pubsub
        sleeps: list[float] = []

        async def _sleep(seconds):
            sleeps.append(seconds)
            if len(sleeps) >= 4:
                raise asyncio.CancelledError

        monkeypatch.setenv("VALKEY_URL", "redis://example:6379/0")
        monkeypatch.setattr(aioredis, "from_url", lambda url, **kw: client)
        monkeypatch.setattr(manager_mod.asyncio, "sleep", _sleep)

        with pytest.raises(asyncio.CancelledError):
            await WebSocketManager()._bridge_loop()

        assert sleeps == [1.0, 2.0, 1.0, 2.0]
