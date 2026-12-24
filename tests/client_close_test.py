from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from typing import TYPE_CHECKING

import pytest
from websockets.asyncio.messages import MAX_FRAGMENTS
from websockets.asyncio.server import serve

from fastapi_websocket_rpc import ProxyEnabledWebSocketClientHandler, WebSocketsClientHandler
from fastapi_websocket_rpc.simplewebsocket import JsonSerializingWebSocket

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Awaitable, Callable

    from websockets.asyncio.server import ServerConnection

    Handler = type[WebSocketsClientHandler | ProxyEnabledWebSocketClientHandler]

both_handlers = pytest.mark.parametrize(
    "handler", [WebSocketsClientHandler, ProxyEnabledWebSocketClientHandler]
)


@asynccontextmanager
async def peer(handle: Callable[[ServerConnection], Awaitable[None]]) -> AsyncGenerator[str]:
    async with serve(handle, "127.0.0.1", 0) as server:
        yield f"ws://127.0.0.1:{next(iter(server.sockets)).getsockname()[1]}/ws"


def rpc_messages(caplog: pytest.LogCaptureFixture) -> list[str]:
    records = [record for record in caplog.records if record.name.startswith("fastapi_ws_rpc")]
    assert all(record.levelname == "WARNING" for record in records)
    return [record.getMessage() for record in records]


@both_handlers
@pytest.mark.parametrize(
    ("code", "logged"), [(1000, False), (1001, False), (1008, True), (1011, True), (4000, True)]
)
async def test_transport_reports_why_the_peer_closed(
    caplog: pytest.LogCaptureFixture, handler: Handler, code: int, *, logged: bool
) -> None:
    async def close(ws: ServerConnection) -> None:
        await ws.send("last")
        await ws.recv()
        await ws.close(code, "bye\n\x1b[31m\N{SNOWMAN}")

    transport = handler()
    socket = JsonSerializingWebSocket(transport)
    async with peer(close) as uri:
        await socket.connect(uri)
        assert await transport.recv() == "last"
        assert (socket.close_code, socket.close_reason) == (None, None)
        await transport.send("close")
        assert await socket.recv() is None
        assert await socket.recv() is None
        assert (socket.close_code, socket.close_reason) == (code, "bye\n\x1b[31m\N{SNOWMAN}")
        await socket.close(1011, "too late")
        assert (socket.close_code, socket.close_reason) == (code, "bye\n\x1b[31m\N{SNOWMAN}")
    expected = f"RPC connection closed ({code}): bye[31m\N{SNOWMAN}"
    assert rpc_messages(caplog) == ([expected] if logged else [])


@both_handlers
async def test_close_frame_without_a_code_is_a_normal_end(
    caplog: pytest.LogCaptureFixture, handler: Handler
) -> None:
    async def close(ws: ServerConnection) -> None:
        ws.transport.write(b"\x88\x00")
        await ws.wait_closed()

    transport = handler()
    async with peer(close) as uri:
        await transport.connect(uri)
        assert await transport.recv() is None
        assert (transport.close_code, transport.close_reason) == (1005, "")
    assert rpc_messages(caplog) == []


@both_handlers
async def test_lost_connection_has_code_1006(
    caplog: pytest.LogCaptureFixture, handler: Handler
) -> None:
    async def drop(ws: ServerConnection) -> None:
        ws.transport.abort()

    transport = handler()
    async with peer(drop) as uri:
        await transport.connect(uri)
        assert await transport.recv() is None
        assert (transport.close_code, transport.close_reason) == (1006, "")
    assert rpc_messages(caplog) == ["RPC connection lost (1006)"]


@both_handlers
async def test_local_close_sends_its_code_and_logs_nothing(
    caplog: pytest.LogCaptureFixture, handler: Handler
) -> None:
    seen = asyncio.get_running_loop().create_future()

    async def wait(ws: ServerConnection) -> None:
        await ws.wait_closed()
        seen.set_result((ws.close_code, ws.close_reason))

    transport = handler()
    async with peer(wait) as uri:
        await transport.connect(uri)
        reading = asyncio.create_task(transport.recv())
        await asyncio.sleep(0.05)
        async with asyncio.timeout(1):
            await transport.close(1008, "refused")
            assert await reading is None
            assert await seen == (1008, "refused")
        assert (transport.close_code, transport.close_reason) == (1008, "refused")
        await transport.close()
        assert transport.close_code == 1008
    assert rpc_messages(caplog) == []


@both_handlers
async def test_concurrent_closes_send_one_close_frame(handler: Handler) -> None:
    seen = asyncio.get_running_loop().create_future()

    async def wait(ws: ServerConnection) -> None:
        await ws.wait_closed()
        seen.set_result(ws.close_code)

    transport = handler()
    async with peer(wait) as uri, asyncio.timeout(1):
        await transport.connect(uri)
        reading = asyncio.create_task(transport.recv())
        await asyncio.sleep(0.05)
        await asyncio.gather(transport.close(4000), transport.close(4001))
        assert await reading is None
        assert await seen == 4000


@pytest.mark.parametrize("max_size", [100, (None, 100), (1000, 100)])
async def test_message_over_max_size_is_logged_with_the_limit(
    caplog: pytest.LogCaptureFixture, max_size: int | tuple[int | None, int]
) -> None:
    seen = asyncio.get_running_loop().create_future()

    async def send(ws: ServerConnection) -> None:
        await ws.send("x" * 101)
        await ws.wait_closed()
        seen.set_result(ws.close_code)

    transport = WebSocketsClientHandler()
    async with peer(send) as uri:
        await transport.connect(uri, max_size=max_size)
        assert await transport.recv() is None
        assert transport.close_code == 1009
        assert await seen == 1009
    [message] = rpc_messages(caplog)
    assert "this client refused a message" in message
    assert "exceeds limit of 100 bytes" in message


async def test_message_with_too_many_frames_is_logged_as_such(
    caplog: pytest.LogCaptureFixture,
) -> None:
    async def send(ws: ServerConnection) -> None:
        ws.transport.write(b"\x01\x01x" + b"\x00\x01x" * MAX_FRAGMENTS)
        await ws.wait_closed()

    transport = WebSocketsClientHandler()
    async with peer(send) as uri:
        await transport.connect(uri, max_size=None)
        assert await transport.recv() is None
        assert transport.close_code == 1009
    [message] = rpc_messages(caplog)
    assert "this client refused a message: too many fragments" in message


@both_handlers
async def test_long_peer_reason_is_logged_on_one_line(
    caplog: pytest.LogCaptureFixture, handler: Handler
) -> None:
    async def close(ws: ServerConnection) -> None:
        await ws.close(1008, "a\r\n" * 41)

    transport = handler()
    async with peer(close) as uri:
        await transport.connect(uri)
        assert await transport.recv() is None
    assert rpc_messages(caplog) == ["RPC connection closed (1008): " + "a" * 41]


async def test_sync_transport_delivers_an_empty_message() -> None:
    async def send(ws: ServerConnection) -> None:
        await ws.send("")
        await ws.send(b"\x00")

    transport = ProxyEnabledWebSocketClientHandler()
    async with peer(send) as uri:
        await transport.connect(uri)
        assert await transport.recv() == ""
        assert await transport.recv() == b"\x00"
        assert await transport.recv() is None


@both_handlers
@pytest.mark.parametrize(("frame", "code"), [(b"\x81\x01\xff", 1007), (b"\x83\x00", 1002)])
async def test_invalid_frame_closes_with_its_code(
    caplog: pytest.LogCaptureFixture, handler: Handler, frame: bytes, code: int
) -> None:
    seen = asyncio.get_running_loop().create_future()

    async def send(ws: ServerConnection) -> None:
        ws.transport.write(frame)
        await ws.wait_closed()
        seen.set_result(ws.close_code)

    transport = handler()
    async with peer(send) as uri:
        await transport.connect(uri)
        assert await transport.recv() is None
        assert transport.close_code == code
        assert await seen == code
    assert len(rpc_messages(caplog)) == 1


@both_handlers
async def test_warning_for_a_close_without_a_reason(
    caplog: pytest.LogCaptureFixture, handler: Handler
) -> None:
    async def restart(ws: ServerConnection) -> None:
        await ws.close(1012)

    transport = handler()
    async with peer(restart) as uri:
        await transport.connect(uri)
        assert await transport.recv() is None
    assert rpc_messages(caplog) == ["RPC connection closed (1012)"]
