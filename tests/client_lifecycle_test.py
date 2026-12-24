from __future__ import annotations

import asyncio
import json
import time
from contextlib import asynccontextmanager, contextmanager
from typing import TYPE_CHECKING, Any, cast

import pytest
from fastapi import FastAPI
from tenacity import retry_if_exception, stop_after_attempt, wait_fixed, wait_none
from typing_extensions import override
from websocket import WebSocket
from websockets.asyncio.server import serve
from websockets.utils import accept_key

from fastapi_websocket_rpc import (
    ProxyEnabledWebSocketClientHandler,
    RpcChannel,
    RpcMethodsBase,
    RpcUtilityMethods,
    WebSocketRpcClient,
    WebsocketRPCEndpoint,
    WebSocketsClientHandler,
    websocket_rpc_client,
)
from fastapi_websocket_rpc.rpc_channel import RpcChannelClosedException, RpcRefusedError

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Awaitable, Callable, Generator

    from websockets.asyncio.server import ServerConnection

    from tests.conftest import Server

    Handler = type[WebSocketsClientHandler | ProxyEnabledWebSocketClientHandler]
    Stop = Callable[[WebSocketRpcClient, asyncio.Task[object]], Awaitable[None]]

AT_ONCE = 1
both_handlers = pytest.mark.parametrize(
    "handler", [WebSocketsClientHandler, ProxyEnabledWebSocketClientHandler]
)


class MutePeer:
    """Accept TCP connections, and at most the opening handshake; never answer again."""

    def __init__(self, *, handshake: bool) -> None:
        self.uri = ""
        self.reached = asyncio.Event()
        self.closed = asyncio.Event()
        self._handshake = handshake
        self._transports: list[asyncio.Transport] = []

    @contextmanager
    def paused(self) -> Generator[None]:
        """Read nothing during the block, so that the client cannot send much more."""
        for transport in self._transports:
            transport.pause_reading()
        try:
            yield
        finally:
            for transport in self._transports:
                transport.resume_reading()

    async def handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self._transports.append(cast("asyncio.Transport", writer.transport))
        request = await reader.readuntil(b"\r\n\r\n")
        if self._handshake:
            headers = dict(line.split(": ", 1) for line in request.decode().split("\r\n")[1:-2])
            key = {name.lower(): value for name, value in headers.items()}["sec-websocket-key"]
            writer.write(
                b"HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\n"
                b"Connection: Upgrade\r\nSec-WebSocket-Accept: "
                + accept_key(key).encode()
                + b"\r\n\r\n"
            )
            await reader.readexactly(1)
        self.reached.set()
        try:
            await reader.read()
        except ConnectionError:
            pass
        finally:
            self.closed.set()
            writer.close()


@asynccontextmanager
async def mute_peer(*, handshake: bool) -> AsyncGenerator[MutePeer]:
    peer = MutePeer(handshake=handshake)
    async with await asyncio.start_server(peer.handle, "127.0.0.1", 0) as server:
        peer.uri = f"ws://127.0.0.1:{server.sockets[0].getsockname()[1]}/ws"
        yield peer


@asynccontextmanager
async def rpc_peer(handler: Callable[[ServerConnection], Awaitable[None]]) -> AsyncGenerator[str]:
    async with serve(handler, "127.0.0.1", 0) as server:
        yield f"ws://127.0.0.1:{next(iter(server.sockets)).getsockname()[1]}/ws"


async def answer_ping(ws: ServerConnection) -> None:
    request = json.loads(await ws.recv())["request"]
    assert request["method"] == "_ping_"
    response = {"result": "pong", "result_type": "str", "call_id": request["call_id"]}
    await ws.send(json.dumps({"request": None, "response": response}))


class UncheckedClient(WebSocketRpcClient):
    """Connect to a peer that answers no RPC ping."""

    @override
    async def wait_on_rpc_ready(self) -> None:
        pass


async def cancel(_client: WebSocketRpcClient, connecting: asyncio.Task[object]) -> None:
    connecting.cancel()
    done, _ = await asyncio.wait({connecting}, timeout=AT_ONCE / 2)
    assert done
    assert connecting.cancelled()


async def close(client: WebSocketRpcClient, connecting: asyncio.Task[object]) -> None:
    await client.close()
    with pytest.raises(RpcChannelClosedException, match="closed while connecting"):
        await connecting


both_stops = pytest.mark.parametrize("stop", [cancel, close])


def rpc_messages(caplog: pytest.LogCaptureFixture) -> list[str]:
    records = [record for record in caplog.records if record.name.startswith("fastapi_ws_rpc")]
    assert all(record.exc_info is None for record in records)
    return [record.getMessage() for record in records]


@both_stops
@both_handlers
@pytest.mark.parametrize("handshake", [False, True])
async def test_stop_during_a_connection_attempt(
    caplog: pytest.LogCaptureFixture, handler: Handler, stop: Stop, *, handshake: bool
) -> None:
    async with mute_peer(handshake=handshake) as peer:
        client = WebSocketRpcClient(peer.uri, websocket_client_handler_cls=handler)
        before = asyncio.all_tasks()
        connecting = asyncio.create_task(client.__aenter__())
        await peer.reached.wait()
        peers = asyncio.all_tasks() - before - {connecting}
        async with asyncio.timeout(AT_ONCE):
            await stop(client, connecting)
            await peer.closed.wait()
        assert asyncio.all_tasks() - before - peers == set()
    assert rpc_messages(caplog) == []


@both_stops
@pytest.mark.parametrize(
    "retry_config",
    [
        {"wait": wait_fixed(60), "reraise": True},
        {"wait": wait_fixed(60), "retry": retry_if_exception(lambda _error: True)},
    ],
)
async def test_stop_between_connection_attempts(
    caplog: pytest.LogCaptureFixture, stop: Stop, retry_config: dict[str, object]
) -> None:
    waiting = asyncio.Event()
    client = WebSocketRpcClient(
        "ws://127.0.0.1:1/ws",
        retry_config={**retry_config, "before_sleep": lambda _state: waiting.set()},
    )
    before = asyncio.all_tasks()
    connecting = asyncio.create_task(client.__aenter__())
    await waiting.wait()
    async with asyncio.timeout(AT_ONCE):
        await stop(client, connecting)
    assert asyncio.all_tasks() == before
    assert len(rpc_messages(caplog)) == 1


async def test_cancellation_ends_an_attempt_whatever_the_retry_predicate() -> None:
    async def retry_everything(_state: object) -> bool:
        return True

    async with mute_peer(handshake=True) as peer:
        client = WebSocketRpcClient(peer.uri, retry_config={"retry": retry_everything})
        connecting = asyncio.create_task(client.__aenter__())
        await peer.reached.wait()
        async with asyncio.timeout(AT_ONCE):
            await cancel(client, connecting)


class HurriedClient(WebSocketRpcClient):
    WAIT_FOR_INITIAL_CONNECTION = 0.1


async def test_reply_to_the_first_ping_may_be_slow() -> None:
    async def answer_late(ws: ServerConnection) -> None:
        async for message in ws:
            await asyncio.sleep(HurriedClient.WAIT_FOR_INITIAL_CONNECTION * 2)
            call_id = json.loads(message)["request"]["call_id"]
            response = {"result": "pong", "result_type": "str", "call_id": call_id}
            await ws.send(json.dumps({"response": response}))

    async with rpc_peer(answer_late) as uri, HurriedClient(uri, retry_config=False) as client:
        assert (await client.ping()).result == "pong"


async def test_server_with_a_slow_on_connect_is_usable(
    run_server: Server, caplog: pytest.LogCaptureFixture
) -> None:
    ready = asyncio.Event()

    async def on_connect(_channel: RpcChannel) -> None:
        await ready.wait()

    app = FastAPI()
    WebsocketRPCEndpoint(RpcUtilityMethods(), on_connect=[on_connect]).register_route(app)
    async with run_server(app) as uri, HurriedClient(uri, retry_config=False) as client:
        assert not ready.is_set()
        assert rpc_messages(caplog) == ["The server has not answered the first RPC ping yet"]
        call = asyncio.create_task(client.call("echo", {"text": "hello"}))
        await asyncio.sleep(0.05)
        ready.set()
        assert (await call).result == "hello"
        assert (await client.ping()).result == "pong"
    assert len(rpc_messages(caplog)) == 1


@both_handlers
async def test_cancelled_close_releases_the_socket(handler: Handler) -> None:
    async with mute_peer(handshake=True) as peer:
        client = UncheckedClient(
            peer.uri, retry_config=False, websocket_client_handler_cls=handler, keep_alive=60
        )
        before = asyncio.all_tasks()
        await client.__aenter__()
        closing = asyncio.create_task(client.close())
        await peer.reached.wait()
        async with asyncio.timeout(AT_ONCE):
            await cancel(client, closing)
            await peer.closed.wait()
        assert client.channel.isClosed()
        assert {task for task in asyncio.all_tasks() - before if "MutePeer" not in repr(task)} == (
            set()
        )


@both_handlers
@pytest.mark.parametrize("waiting", ["reader", "body"])
async def test_cancelling_a_connected_client_ends_at_once(handler: Handler, waiting: str) -> None:
    disconnected: list[RpcChannel] = []

    async def on_disconnect(channel: RpcChannel) -> None:
        await asyncio.sleep(0)
        disconnected.append(channel)

    async with mute_peer(handshake=True) as peer:
        client = UncheckedClient(
            peer.uri,
            retry_config=False,
            on_disconnect=[on_disconnect],
            websocket_client_handler_cls=handler,
        )
        connected = asyncio.Event()

        async def run() -> None:
            async with client:
                connected.set()
                if waiting == "reader":
                    await client.wait_on_reader()
                await asyncio.sleep(60)

        running = asyncio.create_task(run())
        await connected.wait()
        await asyncio.sleep(0.05)
        async with asyncio.timeout(AT_ONCE):
            await cancel(client, running)
            await peer.closed.wait()
        assert disconnected == [client.channel]


async def test_leaving_the_context_by_hand_takes_no_arguments() -> None:
    async def answer(ws: ServerConnection) -> None:
        await answer_ping(ws)
        await ws.wait_closed()

    async with rpc_peer(answer) as uri, asyncio.timeout(AT_ONCE):
        client = await WebSocketRpcClient(uri, retry_config=False).__aenter__()
        await client.__aexit__()
        assert client.channel.isClosed()


@both_handlers
async def test_waiting_on_the_reader_ends_when_another_task_closes(handler: Handler) -> None:
    async def answer(ws: ServerConnection) -> None:
        await answer_ping(ws)
        await ws.wait_closed()

    async with (
        rpc_peer(answer) as uri,
        WebSocketRpcClient(uri, retry_config=False, websocket_client_handler_cls=handler) as client,
        asyncio.timeout(AT_ONCE),
    ):
        waiting = [asyncio.create_task(client.wait_on_reader()) for _ in range(2)]
        await asyncio.sleep(0)
        await client.close()
        assert await asyncio.gather(*waiting, return_exceptions=True) == [None, None]


async def test_cancelled_client_sends_its_close_frame_from_a_slow_thread() -> None:
    ended = asyncio.get_running_loop().create_future()
    connected = asyncio.Event()

    class SlowWebSocket(WebSocket):
        @override
        def send_close(self, *args: Any, **kwargs: Any) -> None:
            time.sleep(0.05)
            super().send_close(*args, **kwargs)

    async def answer(ws: ServerConnection) -> None:
        await answer_ping(ws)
        await ws.wait_closed()
        ended.set_result(ws.close_code)

    async def run(uri: str) -> None:
        async with WebSocketRpcClient(
            uri,
            retry_config=False,
            websocket_client_handler_cls=ProxyEnabledWebSocketClientHandler,
            class_=SlowWebSocket,
        ):
            connected.set()
            await asyncio.sleep(60)

    async with rpc_peer(answer) as uri:
        running = asyncio.create_task(run(uri))
        await connected.wait()
        running.cancel()
        async with asyncio.timeout(AT_ONCE):
            await asyncio.wait({running})
            assert await ended == 1000


@both_handlers
async def test_connection_that_closes_during_on_connect_fails_at_once(
    caplog: pytest.LogCaptureFixture, handler: Handler
) -> None:
    started = asyncio.Event()
    cancelled = asyncio.Event()

    async def on_connect(_channel: RpcChannel) -> None:
        started.set()
        try:
            await asyncio.sleep(60)
        except asyncio.CancelledError:
            cancelled.set()
            raise

    async def close_after_ping(ws: ServerConnection) -> None:
        await answer_ping(ws)
        await started.wait()

    async with rpc_peer(close_after_ping) as uri:
        client = WebSocketRpcClient(
            uri, on_connect=[on_connect], retry_config=False, websocket_client_handler_cls=handler
        )
        before = asyncio.all_tasks()
        with pytest.raises(RpcChannelClosedException):
            async with asyncio.timeout(AT_ONCE):
                await client.__aenter__()
        assert cancelled.is_set()
        assert {task for task in asyncio.all_tasks() - before if "client" in repr(task)} == set()
    assert len(rpc_messages(caplog)) == 1


async def test_closing_the_client_from_on_connect_fails_the_attempt() -> None:
    async def on_connect(_channel: RpcChannel) -> None:
        await client.close()

    async def answer(ws: ServerConnection) -> None:
        await answer_ping(ws)
        await ws.wait_closed()

    async with rpc_peer(answer) as uri:
        client = WebSocketRpcClient(uri, on_connect=[on_connect])
        with pytest.raises(RpcChannelClosedException, match="closed while connecting"):
            async with asyncio.timeout(AT_ONCE):
                await client.__aenter__()
        assert client.channel.isClosed()


@both_handlers
async def test_failed_keep_alive_closes_the_connection(
    caplog: pytest.LogCaptureFixture, handler: Handler
) -> None:
    disconnected: list[RpcChannel] = []

    async def on_disconnect(channel: RpcChannel) -> None:
        await asyncio.sleep(0.01)
        disconnected.append(channel)

    async def stop_answering(ws: ServerConnection) -> None:
        await answer_ping(ws)
        await ws.wait_closed()

    async with rpc_peer(stop_answering) as uri:
        client = WebSocketRpcClient(
            uri,
            retry_config=False,
            default_response_timeout=0.2,
            on_disconnect=[on_disconnect],
            keep_alive=0.01,
            websocket_client_handler_cls=handler,
        )
        async with client, asyncio.timeout(AT_ONCE):
            await client.wait_on_reader()
            assert disconnected == [client.channel]
        assert disconnected == [client.channel]
    assert rpc_messages(caplog) == ["RPC keep-alive failed (TimeoutError)"]


@both_handlers
async def test_lost_server_leaves_no_traceback(
    caplog: pytest.LogCaptureFixture, handler: Handler
) -> None:
    unhandled: list[dict[str, object]] = []
    asyncio.get_running_loop().set_exception_handler(lambda _loop, ctx: unhandled.append(ctx))

    async def drop(ws: ServerConnection) -> None:
        await answer_ping(ws)
        await ws.recv()
        ws.transport.abort()

    async with rpc_peer(drop) as uri:
        client = WebSocketRpcClient(
            uri, retry_config=False, keep_alive=0.01, websocket_client_handler_cls=handler
        )
        async with client, asyncio.timeout(AT_ONCE):
            await client.wait_on_reader()
    assert unhandled == []
    assert len(rpc_messages(caplog)) == 1


async def test_each_failed_attempt_logs_one_line(caplog: pytest.LogCaptureFixture) -> None:
    attempts = 3

    async def on_connect(_channel: RpcChannel) -> None:
        raise LookupError("private")

    async def answer(ws: ServerConnection) -> None:
        await answer_ping(ws)
        await ws.wait_closed()

    async with rpc_peer(answer) as uri:
        client = WebSocketRpcClient(
            uri,
            on_connect=[on_connect],
            retry_config={
                "wait": wait_none(),
                "stop": stop_after_attempt(attempts),
                "reraise": True,
            },
        )
        with pytest.raises(LookupError):
            await client.__aenter__()
    messages = rpc_messages(caplog)
    assert len(messages) == attempts
    assert all("private" not in message for message in messages)


@both_handlers
async def test_attempt_refused_by_the_peer_logs_its_reason_once(
    caplog: pytest.LogCaptureFixture, handler: Handler
) -> None:
    async def refuse(ws: ServerConnection) -> None:
        await ws.recv()
        await ws.close(1008, "not allowed")

    async with rpc_peer(refuse) as uri:
        client = WebSocketRpcClient(uri, retry_config=False, websocket_client_handler_cls=handler)
        with pytest.raises(RpcChannelClosedException):
            async with asyncio.timeout(AT_ONCE):
                await client.__aenter__()
        assert (client.channel.close_code, client.channel.close_reason) == (1008, "not allowed")
    assert rpc_messages(caplog) == ["RPC connection closed (1008): not allowed"]


@both_handlers
async def test_refusal_from_on_connect_reaches_the_peer(
    caplog: pytest.LogCaptureFixture, handler: Handler
) -> None:
    seen = asyncio.get_running_loop().create_future()

    async def on_connect(_channel: RpcChannel) -> None:
        raise RpcRefusedError("wrong server", code=4001)

    async def answer(ws: ServerConnection) -> None:
        await answer_ping(ws)
        await ws.wait_closed()
        seen.set_result((ws.close_code, ws.close_reason))

    async with rpc_peer(answer) as uri:
        client = WebSocketRpcClient(
            uri, on_connect=[on_connect], retry_config=False, websocket_client_handler_cls=handler
        )
        with pytest.raises(RpcRefusedError):
            await client.__aenter__()
        assert await seen == (4001, "wrong server")
    assert len(rpc_messages(caplog)) == 1


@both_handlers
@pytest.mark.parametrize("closed_by", ["peer", "keep-alive"])
async def test_disconnect_callback_can_close_the_client(handler: Handler, closed_by: str) -> None:
    closed = asyncio.Event()

    async def on_disconnect(_channel: RpcChannel) -> None:
        await client.close()
        closed.set()

    async def answer(ws: ServerConnection) -> None:
        await answer_ping(ws)
        if closed_by == "keep-alive":
            await ws.wait_closed()

    async with rpc_peer(answer) as uri:
        client = WebSocketRpcClient(
            uri,
            retry_config=False,
            default_response_timeout=0.1,
            on_disconnect=[on_disconnect],
            keep_alive=0.01,
            websocket_client_handler_cls=handler,
        )
        async with asyncio.timeout(AT_ONCE), client:
            await closed.wait()


@both_handlers
@pytest.mark.parametrize("caller", ["method", "error callback"])
@pytest.mark.parametrize("pause", [None, 0, 0.01])
async def test_closing_the_client_from_its_reader_ends(
    handler: Handler, caller: str, pause: float | None
) -> None:
    connected = asyncio.Event()
    ended = asyncio.Event()

    async def close_client() -> None:
        try:
            await client.close()
        finally:
            ended.set()

    class Methods(RpcMethodsBase):
        async def stop(self) -> None:
            await close_client()

    async def on_error(_channel: RpcChannel, _error: Exception) -> None:
        await close_client()

    async def on_disconnect(_channel: RpcChannel) -> None:
        if pause is not None:
            await asyncio.sleep(pause)

    async def answer(ws: ServerConnection) -> None:
        await answer_ping(ws)
        await connected.wait()
        await ws.send('{"request":{"method":"stop"}}' if caller == "method" else "malformed")
        await ws.wait_closed()

    async with rpc_peer(answer) as uri:
        client = WebSocketRpcClient(
            uri,
            Methods(),
            on_error=[on_error],
            on_disconnect=[on_disconnect],
            retry_config=False,
            keep_alive=60,
            websocket_client_handler_cls=handler,
        )
        before = asyncio.all_tasks()
        async with asyncio.timeout(AT_ONCE), client:
            connected.set()
            await ended.wait()
        assert client.channel.isClosed()
        ending = {task for task in asyncio.all_tasks() - before if "client" in repr(task)}
        if ending:
            _, pending = await asyncio.wait(ending, timeout=AT_ONCE)
            assert pending == set()


@both_handlers
async def test_call_after_the_peer_left_raises_channel_closed(handler: Handler) -> None:
    async with rpc_peer(answer_ping) as uri:
        client = UncheckedClient(uri, retry_config=False, websocket_client_handler_cls=handler)
        async with asyncio.timeout(AT_ONCE), client:
            await client.ping()
            for _ in range(3):
                with pytest.raises(RpcChannelClosedException):
                    await client.call("echo")


async def test_every_attempt_runs_the_callbacks_of_an_iterator() -> None:
    connected = 0

    async def on_connect(_channel: RpcChannel) -> None:
        nonlocal connected
        connected += 1
        if connected == 1:
            raise LookupError

    async def answer(ws: ServerConnection) -> None:
        await answer_ping(ws)
        await ws.wait_closed()

    async with (
        rpc_peer(answer) as uri,
        WebSocketRpcClient(uri, on_connect=iter([on_connect]), retry_config={"wait": wait_none()}),
    ):
        assert connected == 2


async def test_server_may_answer_a_ping_with_any_value() -> None:
    """Released clients accept that too, from a server that does not use this package."""

    async def answer(ws: ServerConnection) -> None:
        async for message in ws:
            call_id = json.loads(message)["request"]["call_id"]
            answered = {"call_id": call_id, "result": True, "result_type": "bool"}
            await ws.send(json.dumps({"response": answered}))

    async with rpc_peer(answer) as uri, WebSocketRpcClient(uri, retry_config=False) as client:
        assert (await client.ping()).result is True


async def test_ping_keeps_its_wire_format() -> None:
    received = asyncio.get_running_loop().create_future()

    async def record(ws: ServerConnection) -> None:
        message = json.loads(await ws.recv())
        received.set_result(message)
        call_id = message["request"]["call_id"]
        await ws.send(
            f'{{"response":{{"result":"pong","result_type":"str","call_id":"{call_id}"}}}}'
        )
        await ws.wait_closed()

    async with rpc_peer(record) as uri, WebSocketRpcClient(uri, retry_config=False):
        message = await received
    call_id = message["request"].pop("call_id")
    assert isinstance(call_id, str)
    request = {"method": "_ping_", "arguments": {}, "typed_results": True}
    assert message == {"request": request, "response": None}


async def test_timeout_of_a_call_replaces_the_default_one() -> None:
    async def answer(ws: ServerConnection) -> None:
        await answer_ping(ws)
        await ws.wait_closed()

    async with (
        rpc_peer(answer) as uri,
        WebSocketRpcClient(uri, retry_config=False, default_response_timeout=60) as client,
    ):
        calling = asyncio.create_task(client.call("never_answered", timeout=0.01))
        await asyncio.wait({calling}, timeout=3)
        assert calling.done()
        assert isinstance(calling.exception(), TimeoutError)


async def test_websocket_client_drops_a_peer_that_ignores_the_close(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(websocket_rpc_client, "CLOSE_TIMEOUT", 0.05)
    async with mute_peer(handshake=True) as peer:
        client = UncheckedClient(
            peer.uri,
            retry_config=False,
            websocket_client_handler_cls=ProxyEnabledWebSocketClientHandler,
        )
        await client.__aenter__()
        async with asyncio.timeout(AT_ONCE):
            await client.close()
            await peer.closed.wait()


async def test_on_connect_of_the_client_may_call_a_server_that_is_not_ready(
    run_server: Server,
) -> None:
    async def slow(_channel: RpcChannel) -> None:
        await asyncio.sleep(HurriedClient.WAIT_FOR_INITIAL_CONNECTION * 8)

    async def call(channel: RpcChannel) -> None:
        replies.append((await channel.other.echo(text="hello")).result)

    replies: list[str] = []
    app = FastAPI()
    WebsocketRPCEndpoint(RpcUtilityMethods(), on_connect=[slow]).register_route(app)
    async with (
        run_server(app) as uri,
        HurriedClient(uri, retry_config=False, on_connect=[call]) as client,
    ):
        assert replies == ["hello"]
        assert not client.channel.isClosed()
