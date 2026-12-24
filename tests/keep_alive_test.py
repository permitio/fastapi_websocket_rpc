"""Pings tell a peer that is busy from one that is gone."""

from __future__ import annotations

import asyncio
import json
from typing import TYPE_CHECKING

import pytest
from fastapi import FastAPI
from typing_extensions import override
from websockets.asyncio.client import connect

from fastapi_websocket_rpc import (
    RpcChannel,
    RpcChannelClosedException,
    RpcMethodsBase,
    WebSocketRpcClient,
    WebsocketRPCEndpoint,
)
from fastapi_websocket_rpc.schemas import RpcMessage, RpcRequest
from tests.channel_test import Socket
from tests.client_lifecycle_test import (
    UncheckedClient,
    both_handlers,
    mute_peer,
    rpc_messages,
    rpc_peer,
)

if TYPE_CHECKING:
    from websockets.asyncio.server import ServerConnection

    from tests.client_lifecycle_test import Handler
    from tests.conftest import Server


class Worker(RpcMethodsBase):
    def __init__(self) -> None:
        self.started = asyncio.Event()
        self.release = asyncio.Event()

    async def work(self) -> str:
        self.started.set()
        await self.release.wait()
        return "done"


class CountingWorker(Worker):
    pings = 0

    @override
    async def _ping_(self) -> str:
        self.pings += 1
        return await super()._ping_()


async def test_ping_does_not_wait_for_a_method_that_runs(run_server: Server) -> None:
    app = FastAPI()
    methods = Worker()
    WebsocketRPCEndpoint(methods).register_route(app)
    async with (
        run_server(app) as uri,
        WebSocketRpcClient(uri, retry_config=False, default_response_timeout=1) as client,
    ):
        work = asyncio.create_task(client.call("work", timeout=None))
        await methods.started.wait()
        for _ in range(2):
            answer = await client.ping()
            assert (answer.result, answer.result_type) == ("pong", "str")
        assert not work.done()
        methods.release.set()
        assert (await work).result == "done"


async def test_ping_of_the_application_waits_for_its_turn(run_server: Server) -> None:
    app = FastAPI()
    methods = CountingWorker()
    WebsocketRPCEndpoint(methods).register_route(app)
    async with run_server(app) as uri, WebSocketRpcClient(uri, retry_config=False) as client:
        work = asyncio.create_task(client.call("work"))
        await methods.started.wait()
        with pytest.raises(TimeoutError):
            await client.call("_ping_", timeout=0.05)
        methods.release.set()
        await client.ping()
        assert work.done()


async def test_ping_with_arguments_closes_the_connection(run_server: Server) -> None:
    app = FastAPI()
    methods = Worker()
    WebsocketRPCEndpoint(methods).register_route(app)
    async with run_server(app) as uri, asyncio.timeout(2), connect(uri) as peer:
        await peer.send('{"request":{"method":"work"}}')
        await methods.started.wait()
        await peer.send('{"request":{"method":"_ping_","arguments":{"unknown":1}}}')
        await peer.wait_closed()
        assert peer.close_code == 1011


async def test_answer_to_a_ping_that_cannot_be_sent_does_not_stop_the_reader() -> None:
    incoming: asyncio.Queue[RpcMessage | None] = asyncio.Queue()
    release = asyncio.Event()

    class CongestedSocket(Socket):
        @override
        async def send(self, msg: RpcMessage) -> None:
            if msg.response is not None:
                await release.wait()
            await super().send(msg)

        @override
        async def recv(self) -> object | None:
            return await incoming.get()

    transport = CongestedSocket()
    channel = RpcChannel(RpcMethodsBase(), transport)
    promise = await channel.async_call("echo", call_id="call")
    serving = asyncio.create_task(channel.serve())
    calls = [str(number) for number in range(5)]
    for call_id in calls:
        request = RpcRequest(method="_ping_", call_id=call_id)
        incoming.put_nowait(RpcMessage(request=request))
    reply = {"result": "read", "result_type": "str", "call_id": "call"}
    incoming.put_nowait(RpcMessage.model_validate({"response": reply}))
    assert (await channel.wait_for_response(promise, timeout=1)).result == "read"
    release.set()
    while len(transport.sent) <= len(calls):  # noqa: ASYNC110 - the socket has no event.
        await asyncio.sleep(0)
    answered = [message.response.call_id for message in transport.sent if message.response]
    assert sorted(str(call_id) for call_id in answered) == calls
    incoming.put_nowait(None)
    await serving


@both_handlers
async def test_keep_alive_waits_for_a_server_that_runs_a_call(handler: Handler) -> None:
    async def run_in_order(ws: ServerConnection) -> None:
        """Answer one request after the other, as the released server does."""
        async for message in ws:
            request = json.loads(message)["request"]
            if request["method"] == "work":
                await asyncio.sleep(0.5)
            answer = "pong" if request["method"] == "_ping_" else "done"
            response = {"result": answer, "result_type": "str", "call_id": request["call_id"]}
            await ws.send(json.dumps({"response": response}))

    async with (
        rpc_peer(run_in_order) as uri,
        WebSocketRpcClient(
            uri,
            retry_config=False,
            keep_alive=0.05,
            default_response_timeout=0.1,
            websocket_client_handler_cls=handler,
        ) as client,
    ):
        assert (await client.call("work", timeout=5)).result == "done"
        await asyncio.sleep(0.3)
        assert (await client.ping()).result == "pong"


@both_handlers
async def test_silent_server_is_found_while_a_call_waits(
    handler: Handler, caplog: pytest.LogCaptureFixture
) -> None:
    async with (
        asyncio.timeout(5),
        mute_peer(handshake=True) as peer,
        UncheckedClient(
            peer.uri,
            retry_config=False,
            keep_alive=0.05,
            default_response_timeout=0.1,
            websocket_client_handler_cls=handler,
            ping_interval=0.2,
            ping_timeout=0.2,
        ) as client,
    ):
        waiting = asyncio.create_task(client.call("work", timeout=None))
        await asyncio.wait({waiting})
        assert isinstance(waiting.exception(), RpcChannelClosedException)
        await client.channel.wait_until_closed()
        assert client.channel.close_code == 1011
    assert len(rpc_messages(caplog)) == 1


@both_handlers
async def test_server_that_does_not_read_a_call_is_found(handler: Handler) -> None:
    async with (
        mute_peer(handshake=True) as peer,
        UncheckedClient(
            peer.uri,
            retry_config=False,
            keep_alive=0.05,
            default_response_timeout=0.2,
            websocket_client_handler_cls=handler,
        ) as client,
    ):
        with peer.paused(), pytest.raises(RpcChannelClosedException):
            async with asyncio.timeout(5):
                await client.call("work", {"text": "x" * 50_000_000}, timeout=None)
