from __future__ import annotations

import asyncio
import logging
from contextlib import suppress
from typing import TYPE_CHECKING

import pytest
from fastapi import FastAPI, WebSocket
from typing_extensions import override
from websockets.asyncio.client import connect
from websockets.exceptions import InvalidStatus

from fastapi_websocket_rpc import (
    ConnectionManager,
    RpcChannel,
    RpcChannelClosedException,
    RpcMethodsBase,
    WebsocketRPCEndpoint,
)
from tests.channel_test import Socket

if TYPE_CHECKING:
    from tests.conftest import Server

IMPLEMENTATIONS = pytest.mark.parametrize(
    "ws",
    [
        "websockets-sansio",
        pytest.param(
            "websockets",
            marks=[
                pytest.mark.filterwarnings("ignore::uvicorn.config.UvicornDeprecationWarning"),
                pytest.mark.filterwarnings("ignore::DeprecationWarning"),
            ],
        ),
    ],
)


class Methods(RpcMethodsBase):
    def __init__(self) -> None:
        self.started = asyncio.Event()

    async def _outlive_the_connection(self) -> None:
        self.started.set()
        with suppress(asyncio.CancelledError):
            await asyncio.Event().wait()

    async def reply_late(self) -> str:
        await self._outlive_the_connection()
        return "too late"

    async def call_late(self) -> None:
        await self._outlive_the_connection()
        await self.channel.other.anything()

    async def wait_for_the_peer(self) -> None:
        self.started.set()
        await self.channel.other.never_answered()

    async def call_twice_at_once(self) -> None:
        self.started.set()
        async with asyncio.TaskGroup() as tasks:
            tasks.create_task(self.channel.other.never_answered())
            tasks.create_task(self.channel.other.never_answered())


class Endings:
    """Record how the connections of an endpoint ended."""

    def __init__(self) -> None:
        self.channels: asyncio.Queue[RpcChannel] = asyncio.Queue()
        self.errors: list[Exception] = []

    async def on_disconnect(self, channel: RpcChannel) -> None:
        self.channels.put_nowait(channel)

    async def on_error(self, _channel: RpcChannel, error: Exception) -> None:
        self.errors.append(error)

    async def next(self) -> tuple[int | None, str | None]:
        channel = await asyncio.wait_for(self.channels.get(), 3)
        return channel.close_code, channel.close_reason


def _logged(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [record.getMessage() for record in caplog.records if record.levelno >= logging.WARNING]


@IMPLEMENTATIONS
async def test_too_big_message_closes_with_1009(
    run_server: Server, caplog: pytest.LogCaptureFixture, ws: str
) -> None:
    endings = Endings()
    app = FastAPI()
    WebsocketRPCEndpoint(
        Methods(), on_disconnect=[endings.on_disconnect], on_error=[endings.on_error]
    ).register_route(app)
    async with run_server(app, ws=ws, ws_max_size=1000) as uri, connect(uri) as peer:
        await peer.send("x" * 2000)
        await asyncio.wait_for(peer.wait_closed(), 3)
        assert peer.close_code == 1009
        await endings.next()
    assert endings.channels.empty()
    assert endings.errors == []
    assert "Traceback" not in caplog.text


async def test_peer_that_left_ends_a_task_group_without_an_error(
    caplog: pytest.LogCaptureFixture,
) -> None:
    endings = Endings()
    methods = Methods()
    channel = RpcChannel(methods, Socket())
    channel.register_error_handler([endings.on_error])
    request = {"request": {"method": "call_twice_at_once"}}
    running = asyncio.create_task(channel.on_message(request))
    await asyncio.wait_for(methods.started.wait(), 3)
    await asyncio.sleep(0.01)
    await channel.on_disconnect()
    with pytest.raises(RpcChannelClosedException):
        await asyncio.wait_for(running, 3)
    assert endings.errors == []
    assert _logged(caplog) == []


async def test_too_big_message_logs_one_warning(
    run_server: Server, caplog: pytest.LogCaptureFixture
) -> None:
    endings = Endings()
    app = FastAPI()
    WebsocketRPCEndpoint(Methods(), on_disconnect=[endings.on_disconnect]).register_route(app)
    async with run_server(app, ws_max_size=1000) as uri, connect(uri) as peer:
        await peer.send("x" * 2000)
        code, _ = await endings.next()
    assert code == 1009
    assert _logged(caplog) == ["RPC connection closed: a message was too big (1009)"]


@IMPLEMENTATIONS
@pytest.mark.parametrize("method", ["reply_late", "call_late", "wait_for_the_peer"])
@pytest.mark.parametrize("abort", [True, False])
async def test_peer_that_left_is_no_error(
    run_server: Server, caplog: pytest.LogCaptureFixture, ws: str, method: str, *, abort: bool
) -> None:
    methods = Methods()
    endings = Endings()
    app = FastAPI()
    WebsocketRPCEndpoint(
        methods, on_disconnect=[endings.on_disconnect], on_error=[endings.on_error]
    ).register_route(app)
    async with run_server(app, ws=ws) as uri, connect(uri) as peer:
        await peer.send(f'{{"request":{{"method":"{method}"}}}}')
        await asyncio.wait_for(methods.started.wait(), 3)
        if abort:
            peer.transport.abort()
        else:
            await peer.close(1001, "restart")
        ended = await endings.next()
    assert endings.channels.empty()
    # The implementations of Uvicorn name a lost connection differently.
    assert ended in ([(1005, ""), (1006, "")] if abort else [(1001, "restart")])
    assert endings.errors == []
    assert _logged(caplog) == []


@IMPLEMENTATIONS
async def test_calls_and_closes_after_the_end(
    run_server: Server, caplog: pytest.LogCaptureFixture, ws: str
) -> None:
    results: asyncio.Queue[object] = asyncio.Queue()

    async def on_disconnect(channel: RpcChannel) -> None:
        for action in (channel.other.anything, channel.close, channel.socket.close):
            try:
                results.put_nowait(await action())
            except Exception as error:  # noqa: BLE001 - the test compares the outcome.
                results.put_nowait(type(error))

    app = FastAPI()
    WebsocketRPCEndpoint(on_disconnect=[on_disconnect]).register_route(app)
    async with run_server(app, ws=ws) as uri, connect(uri) as peer:
        await peer.close()
        outcome = [await asyncio.wait_for(results.get(), 3) for _ in range(3)]
    assert outcome == [RpcChannelClosedException, None, None]
    assert _logged(caplog) == []


@IMPLEMENTATIONS
async def test_application_closes_the_socket_itself(
    run_server: Server, caplog: pytest.LogCaptureFixture, ws: str
) -> None:
    methods = Methods()
    endings = Endings()
    endpoint = WebsocketRPCEndpoint(
        methods, on_disconnect=[endings.on_disconnect], on_error=[endings.on_error]
    )
    app = FastAPI()

    @app.websocket("/ws")
    async def route(websocket: WebSocket) -> None:
        async def expire() -> None:
            await methods.started.wait()
            await websocket.close(1008, "token expired")

        async with asyncio.TaskGroup() as tasks:
            tasks.create_task(expire())
            await endpoint.main_loop(websocket)

    async with run_server(app, ws=ws) as uri, connect(uri) as peer:
        await peer.send('{"request":{"method":"reply_late"}}')
        await asyncio.wait_for(peer.wait_closed(), 3)
        assert (peer.close_code, peer.close_reason) == (1008, "token expired")
        await endings.next()
    assert endings.errors == []
    assert _logged(caplog) == []


async def test_peer_that_leaves_during_the_handshake(
    run_server: Server, caplog: pytest.LogCaptureFixture
) -> None:
    arrived = asyncio.Event()
    left = asyncio.Event()
    served: asyncio.Future[Exception | None] = asyncio.Future()
    endings = Endings()
    endpoint = WebsocketRPCEndpoint(on_disconnect=[endings.on_disconnect])
    app = FastAPI()

    @app.websocket("/ws")
    async def route(websocket: WebSocket) -> None:
        arrived.set()
        await left.wait()
        try:
            await endpoint.main_loop(websocket)
        except Exception as error:  # noqa: BLE001 - the test compares the outcome.
            served.set_result(error)
        else:
            served.set_result(None)

    async with run_server(app) as uri:
        attempt = asyncio.create_task(connect(uri).__aenter__())
        await asyncio.wait_for(arrived.wait(), 3)
        attempt.cancel()
        await asyncio.gather(attempt, return_exceptions=True)
        await asyncio.sleep(0.05)
        left.set()
        assert await asyncio.wait_for(served, 3) is None
    assert endings.channels.empty()
    assert endpoint.manager.active_connections == []
    assert _logged(caplog) == []


async def test_failing_connection_manager_is_not_taken_for_a_peer_that_left(
    run_server: Server, caplog: pytest.LogCaptureFixture
) -> None:
    class Manager(ConnectionManager):
        @override
        async def connect(self, websocket: WebSocket) -> None:
            raise ConnectionRefusedError("the database is down")

    app = FastAPI()
    WebsocketRPCEndpoint(manager=Manager()).register_route(app)
    async with run_server(app) as uri:
        with pytest.raises(InvalidStatus, match="500"):
            await connect(uri)
    assert _logged(caplog) == ["Exception in ASGI application\n"]
    assert "ConnectionRefusedError" in caplog.text
