from __future__ import annotations

import asyncio
import json
import logging
import sys
from contextlib import suppress
from typing import TYPE_CHECKING

import pytest
from fastapi import FastAPI, WebSocket
from typing_extensions import override
from websockets.asyncio.client import connect

from fastapi_websocket_rpc import (
    RpcChannel,
    RpcChannelClosedException,
    RpcMethodsBase,
    RpcRefusedError,
    WebsocketRPCEndpoint,
    rpc_channel,
)
from tests.channel_test import Socket

if TYPE_CHECKING:
    from fastapi_websocket_rpc.schemas import RpcMessage
    from tests.conftest import Server


class Life:
    """An endpoint that records how each main_loop ended and the tasks it left behind."""

    def __init__(self, endpoint: WebsocketRPCEndpoint) -> None:
        self.endpoint = endpoint
        self.app = FastAPI()
        self.disconnected: list[RpcChannel] = []
        self.loop_task: asyncio.Task[None] | None = None
        self.started = asyncio.Event()
        self.ended = asyncio.Event()
        self.left_behind: set[asyncio.Task[object]] = set()
        endpoint.register_disconnect_handler([self._on_disconnect])
        self.app.add_api_websocket_route("/ws", self._route)

    async def _on_disconnect(self, channel: RpcChannel) -> None:
        self.disconnected.append(channel)

    async def _route(self, websocket: WebSocket) -> None:
        before = asyncio.all_tasks()
        self.loop_task = asyncio.create_task(self.endpoint.main_loop(websocket))
        self.started.set()
        await asyncio.wait([self.loop_task])
        self.left_behind = {
            task
            for task in asyncio.all_tasks() - before
            if "fastapi_websocket_rpc" in str(task.get_coro())
        }
        self.ended.set()

    async def wait(self) -> None:
        await asyncio.wait_for(self.ended.wait(), 3)
        assert self.left_behind == set()
        assert len(self.disconnected) == 1
        assert self.endpoint.manager.active_connections == []


class Methods(RpcMethodsBase):
    def __init__(self) -> None:
        self.running = asyncio.Event()

    async def hang(self) -> None:
        self.running.set()
        await asyncio.Event().wait()

    async def await_cancelled_task(self) -> None:
        task = asyncio.create_task(asyncio.sleep(10))
        task.cancel()
        await task


def _warnings(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [record.getMessage() for record in caplog.records if record.levelno >= logging.WARNING]


@pytest.mark.parametrize("when", ["idle", "in a method", "in on_connect"])
async def test_cancelled_main_loop_ends_everything(run_server: Server, when: str) -> None:
    methods = Methods()

    async def on_connect(_channel: RpcChannel) -> None:
        if when == "in on_connect":
            await methods.hang()

    life = Life(WebsocketRPCEndpoint(methods, on_connect=[on_connect]))
    async with run_server(life.app) as uri, connect(uri) as peer:
        await asyncio.wait_for(life.started.wait(), 3)
        if when == "in a method":
            await peer.send('{"request":{"method":"hang"}}')
        if when == "idle":
            await peer.send('{"request":{"method":"_ping_"}}')
            await peer.recv()
        else:
            await asyncio.wait_for(methods.running.wait(), 3)
        assert life.loop_task is not None
        life.loop_task.cancel()
        await life.wait()
        assert life.loop_task.cancelled()


async def test_application_chooses_the_close_frame_after_a_cancellation(
    run_server: Server,
) -> None:
    ended: list[RpcChannel] = []

    async def on_disconnect(channel: RpcChannel) -> None:
        ended.append(channel)

    endpoint = WebsocketRPCEndpoint(on_disconnect=[on_disconnect])
    app = FastAPI()

    @app.websocket("/ws")
    async def route(websocket: WebSocket) -> None:
        with suppress(TimeoutError):
            async with asyncio.timeout(0.05):
                await endpoint.main_loop(websocket)
        assert len(ended) == 1
        await websocket.close(4001, "session expired")

    async with run_server(app) as uri, connect(uri) as peer:
        await asyncio.wait_for(peer.wait_closed(), 3)
        assert (peer.close_code, peer.close_reason) == (4001, "session expired")


async def test_cancellation_wins_over_an_error_while_cleaning_up(
    run_server: Server, caplog: pytest.LogCaptureFixture
) -> None:
    class FailingCleanup(Methods):
        @override
        async def hang(self) -> None:
            try:
                await super().hang()
            finally:
                raise RuntimeError("private detail")

    methods = FailingCleanup()
    life = Life(WebsocketRPCEndpoint(methods))
    async with run_server(life.app) as uri, connect(uri) as peer:
        await peer.send('{"request":{"method":"hang"}}')
        await asyncio.wait_for(methods.running.wait(), 3)
        assert life.loop_task is not None
        life.loop_task.cancel()
        await life.wait()
    assert life.loop_task.cancelled()
    assert _warnings(caplog) == []


async def test_peer_leaves_while_on_connect_hangs(
    run_server: Server, caplog: pytest.LogCaptureFixture
) -> None:
    methods = Methods()
    cancelled = asyncio.Event()

    async def hang(_channel: RpcChannel) -> None:
        try:
            await methods.hang()
        except asyncio.CancelledError:
            cancelled.set()
            raise

    life = Life(WebsocketRPCEndpoint(methods, on_connect=[hang]))
    async with run_server(life.app) as uri, connect(uri) as peer:
        await asyncio.wait_for(methods.running.wait(), 3)
        await peer.close()
        await life.wait()
    assert cancelled.is_set()
    assert _warnings(caplog) == []


async def test_failing_on_connect_cancels_the_other_callbacks(
    run_server: Server, caplog: pytest.LogCaptureFixture
) -> None:
    methods = Methods()
    outcome: list[str] = []

    async def hang(_channel: RpcChannel) -> None:
        try:
            await methods.hang()
        except asyncio.CancelledError:
            outcome.append("cancelled")
            raise

    async def refuse(_channel: RpcChannel) -> None:
        await methods.running.wait()
        raise RpcRefusedError("not now", 1013)

    life = Life(WebsocketRPCEndpoint(methods, on_connect=[hang, refuse]))
    async with run_server(life.app) as uri, connect(uri) as peer:
        await asyncio.wait_for(peer.wait_closed(), 3)
        assert (peer.close_code, peer.close_reason) == (1013, "not now")
        await life.wait()
    assert outcome == ["cancelled"]
    assert _warnings(caplog) == ["RPC connection refused (1013): 'not now'"]


async def test_method_that_ends_as_cancelled_closes_the_connection(run_server: Server) -> None:
    life = Life(WebsocketRPCEndpoint(Methods()))
    async with run_server(life.app) as uri, connect(uri) as peer:
        await peer.send('{"request":{"method":"await_cancelled_task"}}')
        await asyncio.wait_for(peer.wait_closed(), 3)
        assert (peer.close_code, peer.close_reason) == (1011, "internal error")
        await life.wait()


async def test_close_does_not_wait_for_a_peer_that_never_reads(
    run_server: Server, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(rpc_channel, "CLOSE_TIMEOUT_SECONDS", 0.1, raising=False)
    channels: asyncio.Queue[RpcChannel] = asyncio.Queue()
    paused = asyncio.Event()

    async def flood(channel: RpcChannel) -> None:
        channels.put_nowait(channel)
        await paused.wait()
        while True:
            await channel.async_call("notify", {"data": "x" * 10_000})

    life = Life(WebsocketRPCEndpoint(on_connect=[flood]))
    async with run_server(life.app) as uri, connect(uri, max_size=None) as peer:
        channel = await asyncio.wait_for(channels.get(), 3)
        peer.transport.pause_reading()
        paused.set()
        sent = -1
        while sent != len(channel.requests):
            sent = len(channel.requests)
            await asyncio.sleep(0.05)
        await asyncio.wait_for(channel.close(1013, "too slow"), 3)
        await life.wait()
        assert (channel.close_code, channel.close_reason) == (1013, "too slow")
        peer.transport.abort()


@pytest.mark.parametrize("arrives", [True, False])
async def test_remote_id_in_on_disconnect(run_server: Server, *, arrives: bool) -> None:
    outcome: asyncio.Future[str | Exception] = asyncio.Future()

    async def on_disconnect(channel: RpcChannel) -> None:
        try:
            outcome.set_result(await channel.get_other_channel_id())
        except RpcChannelClosedException as error:
            outcome.set_result(error)

    life = Life(WebsocketRPCEndpoint(on_disconnect=[on_disconnect], rpc_channel_get_remote_id=True))
    async with run_server(life.app) as uri, connect(uri) as peer:
        request = await asyncio.wait_for(peer.recv(), 3)
        call_id = json.loads(request)["request"]["call_id"]
        if arrives:
            await peer.send(
                f'{{"response":{{"result":"peer","result_type":"str","call_id":"{call_id}"}}}}'
            )
            await peer.send('{"request":{"method":"_ping_"}}')
            await peer.recv()
        await peer.close()
        await life.wait()
    result = await outcome
    assert result == "peer" if arrives else isinstance(result, RpcChannelClosedException)


async def test_remote_id_that_never_arrives_ends_the_wait_of_a_method() -> None:
    class BlockedSocket(Socket):
        @override
        async def send(self, msg: RpcMessage) -> None:
            await asyncio.Event().wait()

    channel = RpcChannel(RpcMethodsBase(), BlockedSocket(), sync_channel_id=True)
    await channel.on_connect()
    waiting = asyncio.create_task(channel.get_other_channel_id())
    await asyncio.sleep(0.01)
    await channel.close()
    with pytest.raises(RpcChannelClosedException):
        await asyncio.wait_for(waiting, 3)


async def test_on_disconnect_runs_once_for_concurrent_closes(
    caplog: pytest.LogCaptureFixture,
) -> None:
    events: list[str] = []
    resume = asyncio.Event()

    async def slow(channel: RpcChannel) -> None:
        events.append("start")
        await resume.wait()
        # A callback may close its own channel without waiting for itself.
        await channel.close()
        events.append("end")

    async def fail(_channel: RpcChannel) -> None:
        raise RuntimeError("private detail")

    channel = RpcChannel(RpcMethodsBase(), Socket())
    channel.register_disconnect_handler([fail, slow])
    closes = [asyncio.create_task(channel.close()) for _ in range(3)]
    ending = asyncio.create_task(channel.on_disconnect())
    await asyncio.sleep(0.01)
    assert not any(task.done() for task in [*closes, ending])
    closes[0].cancel()
    await asyncio.wait([closes[0]], timeout=3)
    resume.set()
    await asyncio.wait_for(asyncio.gather(*closes[1:], ending), 3)
    await channel.close()
    assert closes[0].cancelled()
    assert events == ["start", "end"]
    [warning] = _warnings(caplog)
    assert warning.startswith("An RPC disconnect callback failed (RuntimeError) at ")


# Python 3.12 added eager tasks. CI accepts no skipped test.
if sys.version_info >= (3, 12):

    async def test_on_disconnect_runs_once_with_eager_tasks() -> None:
        asyncio.get_running_loop().set_task_factory(asyncio.eager_task_factory)
        events: list[str] = []

        async def close_again(channel: RpcChannel) -> None:
            events.append("start")
            if len(events) < 5:
                await channel.close()

        channel = RpcChannel(RpcMethodsBase(), Socket())
        channel.register_disconnect_handler([close_again])
        await asyncio.wait_for(channel.close(), 3)
        assert events == ["start"]


@pytest.mark.parametrize("together", [True, False])
async def test_disconnect_callbacks_that_close_each_other(*, together: bool) -> None:
    channels = [RpcChannel(RpcMethodsBase(), Socket()) for _ in range(2)]
    ended: list[RpcChannel] = []

    async def close_the_other(channel: RpcChannel) -> None:
        await asyncio.sleep(0)
        await channels[channel is channels[0]].close()
        ended.append(channel)

    for channel in channels:
        channel.register_disconnect_handler([close_the_other])
    closing = channels if together else channels[:1]
    async with asyncio.timeout(3):
        await asyncio.gather(*(channel.close() for channel in closing))
        await asyncio.gather(*(channel.close() for channel in channels))
    assert set(ended) == set(channels)


async def test_task_of_a_disconnect_callback_waits_for_later_channels() -> None:
    events: list[str] = []
    later: list[asyncio.Task[None]] = []
    resume = asyncio.Event()

    async def slow(_channel: RpcChannel) -> None:
        await asyncio.sleep(0.01)
        events.append("callback")

    async def use_another_channel() -> None:
        await resume.wait()
        channel = RpcChannel(RpcMethodsBase(), Socket())
        channel.register_disconnect_handler([slow])
        await channel.close()
        events.append("closed")

    async def reconnect(_channel: RpcChannel) -> None:
        later.append(asyncio.create_task(use_another_channel()))

    channel = RpcChannel(RpcMethodsBase(), Socket())
    channel.register_disconnect_handler([reconnect])
    await channel.close()
    resume.set()
    await asyncio.wait_for(later[0], 3)
    assert events == ["callback", "closed"]


async def test_serializer_that_fails_to_start_closes_the_socket(
    run_server: Server, caplog: pytest.LogCaptureFixture
) -> None:
    def broken(_transport: object) -> Socket:
        raise RuntimeError("private detail")

    app = FastAPI()
    endpoint = WebsocketRPCEndpoint(serializing_socket_cls=broken)
    endpoint.register_route(app)
    async with run_server(app) as uri, connect(uri) as peer:
        await asyncio.wait_for(peer.wait_closed(), 3)
        assert (peer.close_code, peer.close_reason) == (1011, "internal error")
    assert endpoint.manager.active_connections == []
    [warning] = _warnings(caplog)
    assert warning.startswith("RPC connection failed (RuntimeError) at ")


async def test_serializer_that_fails_after_the_peer_left_is_logged_once(
    run_server: Server, caplog: pytest.LogCaptureFixture
) -> None:
    def broken(_transport: object) -> Socket:
        raise RuntimeError("private detail")

    app = FastAPI()
    endpoint = WebsocketRPCEndpoint(serializing_socket_cls=broken)
    accepted = asyncio.Event()
    left = asyncio.Event()
    outcome: asyncio.Future[object] = asyncio.Future()

    @app.websocket("/ws")
    async def route(websocket: WebSocket) -> None:
        await websocket.accept()
        accepted.set()
        await left.wait()
        serving = endpoint.main_loop(websocket)
        outcome.set_result((await asyncio.gather(serving, return_exceptions=True))[0])

    async with run_server(app) as uri, connect(uri) as peer:
        await asyncio.wait_for(accepted.wait(), 3)
        peer.transport.abort()
        await asyncio.sleep(0.05)
        left.set()
        assert await asyncio.wait_for(outcome, 3) is None
    assert endpoint.manager.active_connections == []
    [warning] = _warnings(caplog)
    assert warning.startswith("RPC connection failed (RuntimeError) at ")
