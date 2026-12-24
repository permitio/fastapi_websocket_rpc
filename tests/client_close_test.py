from __future__ import annotations

import asyncio
import threading
from contextlib import asynccontextmanager, suppress
from typing import TYPE_CHECKING

import pytest
from websockets.asyncio.messages import MAX_FRAGMENTS
from websockets.asyncio.server import serve
from websockets.exceptions import ConnectionClosed

from fastapi_websocket_rpc import ProxyEnabledWebSocketClientHandler, WebSocketsClientHandler
from fastapi_websocket_rpc.rpc_channel import RpcChannelClosedException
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


@pytest.mark.parametrize(
    ("handler", "max_size", "message"),
    [
        (WebSocketsClientHandler, 100, "x" * 101),
        (WebSocketsClientHandler, 100, ["x" * 60, "x" * 41]),
        (WebSocketsClientHandler, (None, 100), "x" * 101),
        (WebSocketsClientHandler, (1000, 100), "x" * 101),
        (ProxyEnabledWebSocketClientHandler, 100, "x" * 101),
        (ProxyEnabledWebSocketClientHandler, 100, ["x" * 60, "x" * 41]),
    ],
)
async def test_message_over_max_size_is_logged_with_the_limit(
    caplog: pytest.LogCaptureFixture,
    handler: Handler,
    max_size: int | tuple[int | None, int],
    message: str | list[str],
) -> None:
    seen = asyncio.get_running_loop().create_future()

    async def send(ws: ServerConnection) -> None:
        with suppress(ConnectionClosed):
            await ws.send(message)
        await ws.wait_closed()
        seen.set_result(ws.close_code)

    transport = handler()
    async with peer(send) as uri:
        await transport.connect(uri, max_size=max_size)
        assert await transport.recv() is None
        assert transport.close_code == 1009
        assert await seen == 1009
    [warning] = rpc_messages(caplog)
    assert "this client refused a message" in warning
    assert "exceeds limit of 100 bytes" in warning


async def test_sync_transport_delivers_messages_up_to_max_size() -> None:
    async def send(ws: ServerConnection) -> None:
        for _ in range(2):
            await ws.send("x" * 100)
            await ws.send(["x" * 60, "x" * 40])
        await ws.wait_closed()

    transport = ProxyEnabledWebSocketClientHandler()
    async with peer(send) as uri:
        await transport.connect(uri, max_size=100)
        assert [await transport.recv() for _ in range(4)] == ["x" * 100] * 4
        await transport.close()


@both_handlers
async def test_default_max_size_is_one_mebibyte_and_none_lifts_it(handler: Handler) -> None:
    seen: list[int | None] = []

    async def send(ws: ServerConnection) -> None:
        with suppress(ConnectionClosed):
            await ws.send(b"x" * 2**20)
            # Far more than the buffers of the sockets hold.
            await ws.send(b"x" * 2**24)
        await ws.wait_closed()
        seen.append(ws.close_code)

    async with peer(send) as uri:
        limited, unlimited = handler(), handler()
        await limited.connect(uri)
        assert len(await limited.recv() or b"") == 2**20
        assert await limited.recv() is None
        assert limited.close_code == 1009
        await unlimited.connect(uri, max_size=None)
        assert len(await unlimited.recv() or b"") == 2**20
        assert len(await unlimited.recv() or b"") == 2**24
        await unlimited.close()
    assert seen == [1009, 1000]


async def test_sync_transport_refuses_a_message_before_it_arrives() -> None:
    async def announce(ws: ServerConnection) -> None:
        ws.transport.write(b"\x82\x7f" + (2**40).to_bytes(8))
        await ws.wait_closed()

    transport = ProxyEnabledWebSocketClientHandler()
    async with peer(announce) as uri:
        await transport.connect(uri)
        async with asyncio.timeout(1):
            assert await transport.recv() is None
        assert transport.close_code == 1009


@both_handlers
async def test_peer_that_is_still_sending_learns_why_its_message_was_refused(
    handler: Handler,
) -> None:
    seen = asyncio.get_running_loop().create_future()

    async def send(ws: ServerConnection) -> None:
        ws.transport.pause_reading()
        with suppress(ConnectionClosed):
            for _ in range(10):
                await ws.send("x" * 101)
                await asyncio.sleep(0.01)
        ws.transport.resume_reading()
        await ws.wait_closed()
        seen.set_result(ws.close_code)

    transport = handler()
    async with peer(send) as uri, asyncio.timeout(5):
        await transport.connect(uri, max_size=100)
        assert await transport.recv() is None
        assert await seen == 1009


async def test_client_that_is_still_sending_learns_why_its_message_was_refused() -> None:
    async def refuse(ws: ServerConnection) -> None:
        ws.transport.pause_reading()
        await asyncio.sleep(0.1)  # Until the message fills the buffers of the sockets.
        ws.transport.write(b"\x88\x02" + (1009).to_bytes(2))
        ws.transport.write_eof()
        await ended.wait()
        ws.transport.abort()

    ended = asyncio.Event()
    transport = ProxyEnabledWebSocketClientHandler()
    async with peer(refuse) as uri:
        await transport.connect(uri)
        sending = asyncio.create_task(transport.send("x" * 2**24))
        try:
            async with asyncio.timeout(2):
                assert await transport.recv() is None
                assert transport.close_code == 1009
                with pytest.raises(RpcChannelClosedException):
                    await sending
        finally:
            ended.set()


async def flood(ws: ServerConnection) -> None:
    ws.transport.pause_reading()
    ws.transport.write(b"\x82\x7f" + (2**40).to_bytes(8))
    while not ws.transport.is_closing():
        ws.transport.write(b"x" * 1000)
        await asyncio.sleep(0.01)


async def test_closing_the_sync_transport_while_it_refuses_a_message_ends_its_threads(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("fastapi_websocket_rpc.websocket_rpc_client.CLOSE_TIMEOUT", 0.5)
    before = set(threading.enumerate())
    transport = ProxyEnabledWebSocketClientHandler()
    async with peer(flood) as uri, asyncio.timeout(5):
        await transport.connect(uri)
        reading = asyncio.create_task(transport.recv())
        await asyncio.sleep(0.1)
        assert transport.close_code == 1009
        reading.cancel()
        await transport.close()
        for thread in set(threading.enumerate()) - before:
            if "rpc-websocket" in thread.name:
                await asyncio.to_thread(thread.join, 2)
                assert not thread.is_alive()


async def test_sync_transport_does_not_wait_long_for_a_peer_that_goes_on_sending(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("fastapi_websocket_rpc.websocket_rpc_client.CLOSE_TIMEOUT", 0.1)

    transport = ProxyEnabledWebSocketClientHandler()
    async with peer(flood) as uri:
        await transport.connect(uri)
        async with asyncio.timeout(1):
            assert await transport.recv() is None
        assert transport.close_code == 1009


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
