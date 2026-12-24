"""The websocket-client transport blocks threads, so it needs limits that asyncio has built in."""

from __future__ import annotations

import asyncio
import errno
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from socket import socket
from typing import TYPE_CHECKING, Any

import pytest
from typing_extensions import override
from websocket import WebSocket
from websockets.asyncio.server import serve

from fastapi_websocket_rpc import ProxyEnabledWebSocketClientHandler, websocket_rpc_client
from fastapi_websocket_rpc.rpc_channel import RpcChannelClosedException
from fastapi_websocket_rpc.schemas import WebSocketFrameType
from tests.client_lifecycle_test import mute_peer

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator

    from websockets.asyncio.server import ServerConnection


@asynccontextmanager
async def echo_server() -> AsyncGenerator[str]:
    async def echo(ws: ServerConnection) -> None:
        async for message in ws:
            await ws.send(message)

    async with serve(echo, "127.0.0.1", 0) as server:
        yield f"ws://127.0.0.1:{next(iter(server.sockets)).getsockname()[1]}/ws"


class DeadHostSocket(socket):
    """Fail as the system does after its TCP keep-alive probes got no answer."""

    @override
    def recv(self, _size: int, _flags: int = 0) -> bytes:
        raise TimeoutError(errno.ETIMEDOUT, "Operation timed out")

    @override
    def send(self, _data: object, _flags: int = 0) -> int:
        raise TimeoutError(errno.ETIMEDOUT, "Operation timed out")


@pytest.mark.parametrize("options", [{}, {"timeout": 0.2}])
async def test_unanswered_handshake_ends_after_the_timeout(
    monkeypatch: pytest.MonkeyPatch, options: dict[str, float]
) -> None:
    if not options:
        monkeypatch.setattr(websocket_rpc_client, "OPEN_TIMEOUT", 0.2)
    released = asyncio.Event()

    async def trickle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        # Each byte arrives before the timeout of a single read.
        await reader.readuntil(b"\r\n\r\n")
        # A reset sets the exception and never the end of the stream.
        while not (reader.at_eof() or reader.exception()):
            writer.write(b"H")
            await asyncio.sleep(0.05)
        released.set()
        writer.close()

    transport = ProxyEnabledWebSocketClientHandler()
    async with await asyncio.start_server(trickle, "127.0.0.1", 0) as server:
        uri = f"ws://127.0.0.1:{server.sockets[0].getsockname()[1]}/ws"
        async with asyncio.timeout(2):
            with pytest.raises(TimeoutError, match="opening handshake"):
                await transport.connect(uri, **options)
        async with asyncio.timeout(1):
            await released.wait()


async def test_transport_can_connect_after_a_failed_attempt() -> None:
    transport = ProxyEnabledWebSocketClientHandler()
    with pytest.raises(ConnectionRefusedError):
        await transport.connect("ws://127.0.0.1:1/ws")
    async with echo_server() as uri:
        await transport.connect(uri, frame_type=WebSocketFrameType.Binary)
        await transport.send(b"\x00\xff")
        assert await transport.recv() == b"\x00\xff"
        await transport.close()


async def test_timeout_does_not_end_an_idle_connection() -> None:
    transport = ProxyEnabledWebSocketClientHandler()
    async with echo_server() as uri:
        await transport.connect(uri, timeout=0.2)
        reading = asyncio.create_task(transport.recv())
        await asyncio.sleep(0.5)
        await transport.send("late")
        assert await reading == "late"
        await transport.close()


async def test_open_connections_leave_the_default_threads_free() -> None:
    asyncio.get_running_loop().set_default_executor(ThreadPoolExecutor(1))
    before = set(threading.enumerate())
    transports = [ProxyEnabledWebSocketClientHandler() for _ in range(3)]
    async with echo_server() as uri, asyncio.timeout(5):
        for transport in transports:
            await transport.connect(uri)
        reads = [asyncio.create_task(transport.recv()) for transport in transports]
        await asyncio.sleep(0.05)
        await asyncio.to_thread(int)
        for transport in transports:
            await transport.send("hello")
        assert await asyncio.gather(*reads) == ["hello"] * 3
        for transport in transports:
            await transport.close()
            with pytest.raises(RpcChannelClosedException):
                await transport.send("too late")
            assert await transport.recv() is None
        for thread in set(threading.enumerate()) - before:
            if "rpc-websocket" in thread.name:
                await asyncio.to_thread(thread.join, 2)
                assert not thread.is_alive()


async def test_host_that_stops_answering_is_a_lost_connection() -> None:
    class DeadHost(WebSocket):
        @override
        def connect(self, url: str, **options: Any) -> None:
            super().connect(url, **options)
            assert self.sock is not None
            self.sock = DeadHostSocket(fileno=self.sock.detach())

    transport = ProxyEnabledWebSocketClientHandler()
    async with echo_server() as uri:
        await transport.connect(uri, class_=DeadHost)
        with pytest.raises(RpcChannelClosedException):
            await transport.send("hello")
        assert await transport.recv() is None
        assert transport.close_code == 1006


async def test_answered_pings_keep_an_idle_connection() -> None:
    transport = ProxyEnabledWebSocketClientHandler()
    async with echo_server() as uri:
        await transport.connect(uri, ping_interval=0.05, ping_timeout=0.2)
        reading = asyncio.create_task(transport.recv())
        await asyncio.sleep(0.6)
        await transport.send("late")
        assert await reading == "late"
        await transport.close()


async def test_pings_need_no_answer_while_nothing_reads() -> None:
    transport = ProxyEnabledWebSocketClientHandler()
    async with echo_server() as uri:
        await transport.connect(uri, ping_interval=0.05, ping_timeout=0.2)
        await asyncio.sleep(0.4)
        await transport.send("late")
        assert await transport.recv() == "late"
        await transport.close()


async def test_reader_that_has_just_started_gets_time_to_find_the_answer() -> None:
    class SlowWebSocket(WebSocket):
        @override
        def recv_frame(self) -> object:
            time.sleep(0.2)
            return super().recv_frame()

    transport = ProxyEnabledWebSocketClientHandler()
    async with echo_server() as uri:
        await transport.connect(uri, ping_interval=0.05, ping_timeout=0.4, class_=SlowWebSocket)
        # The first ping times out after 0.45 seconds, while the answer is being read.
        await asyncio.sleep(0.35)
        reading = asyncio.create_task(transport.recv())
        await asyncio.sleep(0.3)
        await transport.send("late")
        assert await reading == "late"
        await transport.close()


async def test_peer_that_answers_no_ping_ends_the_connection() -> None:
    transport = ProxyEnabledWebSocketClientHandler()
    async with mute_peer(handshake=True) as peer, asyncio.timeout(2):
        await transport.connect(peer.uri, ping_interval=0.1, ping_timeout=0.1)
        assert await transport.recv() is None
        assert (transport.close_code, transport.close_reason) == (1011, "keepalive ping timeout")
        await peer.closed.wait()


async def test_ping_finds_a_peer_that_froze_during_a_send() -> None:
    transport = ProxyEnabledWebSocketClientHandler()
    async with mute_peer(handshake=True) as peer:
        await transport.connect(peer.uri, ping_interval=0.1, ping_timeout=0.1)
        with peer.paused():
            sending = asyncio.create_task(transport.send("x" * 10_000_000))
            reading = asyncio.create_task(transport.recv())
            done, _ = await asyncio.wait({reading}, timeout=2)
            await transport.close()
            with pytest.raises(RpcChannelClosedException):
                await sending
        assert done
        assert (transport.close_code, transport.close_reason) == (1011, "keepalive ping timeout")


async def test_closing_transport_sends_no_ping(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(websocket_rpc_client, "CLOSE_TIMEOUT", 0.4)
    pings = 0

    class CountingWebSocket(WebSocket):
        @override
        def ping(self, payload: str | bytes = "") -> None:
            nonlocal pings
            pings += 1
            super().ping(payload)

    transport = ProxyEnabledWebSocketClientHandler()
    async with mute_peer(handshake=True) as peer:
        await transport.connect(peer.uri, ping_interval=0.1, class_=CountingWebSocket)
        await transport.close()
    assert pings == 0
