from __future__ import annotations

import asyncio
from contextlib import suppress
from typing import TYPE_CHECKING

import pytest
from typing_extensions import override

from fastapi_websocket_rpc import (
    NoResponse,
    RpcChannel,
    RpcMethodsBase,
    RpcRefusedError,
    WebSocketRpcClient,
    WebSocketsClientHandler,
)
from tests.channel_test import Socket
from tests.client_lifecycle_test import answer_ping, rpc_peer

if TYPE_CHECKING:
    from websockets.asyncio.server import ServerConnection


class LeavingPeer(Socket):
    """Deliver some requests, then leave when told to."""

    def __init__(self, *methods: str, last_message: object = None) -> None:
        super().__init__()
        self.requests = [{"request": {"method": method}} for method in methods]
        self.left = asyncio.Event()
        self.last_message = last_message

    @override
    async def recv(self) -> object | None:
        if self.requests:
            return self.requests.pop(0)
        await self.left.wait()
        return self.last_message


class Methods(RpcMethodsBase):
    def __init__(self) -> None:
        self.started = asyncio.Event()
        self.resume = asyncio.Event()
        self.events: list[str] = []

    async def ignore_cancellation(self) -> type[NoResponse]:
        self.started.set()
        with suppress(asyncio.CancelledError):
            await asyncio.Event().wait()
        return NoResponse

    async def clean_up_after_a_call(self) -> None:
        calling = asyncio.create_task(self.channel.call("never_answered"))
        self.started.set()
        try:
            await asyncio.Event().wait()
        finally:
            await asyncio.wait([calling])
            self.events.append(type(calling.exception()).__name__)

    async def call_later(self) -> None:
        self.started.set()
        await self.resume.wait()
        await self.channel.call("anything")

    async def record(self) -> type[NoResponse]:
        self.events.append("record")
        return NoResponse


async def test_method_that_ignores_its_cancellation_ends_with_the_connection() -> None:
    methods, socket = Methods(), LeavingPeer("ignore_cancellation", "record")
    serving = asyncio.create_task(RpcChannel(methods, socket).serve())
    await methods.started.wait()
    socket.left.set()
    done, _ = await asyncio.wait([serving], timeout=1)
    serving.cancel()
    assert done
    assert methods.events == []


@pytest.mark.parametrize("last_message", [None, "malformed"])
async def test_calls_end_when_no_reply_can_arrive(last_message: object) -> None:
    methods = Methods()
    socket = LeavingPeer("clean_up_after_a_call", last_message=last_message)
    channel = RpcChannel(methods, socket)
    serving = asyncio.create_task(channel.serve())
    await methods.started.wait()
    await asyncio.sleep(0.01)
    socket.left.set()
    done, _ = await asyncio.wait([serving], timeout=1)
    await channel.on_disconnect()
    await asyncio.gather(serving, return_exceptions=True)
    assert done
    assert methods.events == ["RpcChannelClosedException"]


async def test_call_after_a_malformed_message_keeps_its_refusal() -> None:
    errors: list[str] = []
    methods = Methods()
    socket = LeavingPeer("call_later", last_message="malformed")
    channel = RpcChannel(methods, socket)

    async def on_error(_channel: RpcChannel, error: Exception) -> None:
        errors.append(type(error).__name__)
        methods.resume.set()
        await asyncio.sleep(0.01)
        errors.append("handled")

    channel.register_error_handler([on_error])
    serving = asyncio.create_task(channel.serve())
    await methods.started.wait()
    socket.left.set()
    with pytest.raises(RpcRefusedError, match="not an RPC message"):
        await asyncio.wait_for(serving, 1)
    assert errors == ["ValidationError", "handled"]
    assert channel.close_code == 1008


class SlowlyClosing(WebSocketsClientHandler):
    @override
    async def close(self, code: int = 1000, reason: str = "") -> None:
        try:
            await asyncio.sleep(0.05)
        finally:
            await super().close(code, reason)


@pytest.mark.parametrize("closed_by_method", ["own client", "other client"])
@pytest.mark.parametrize("closed_by_callback", ["nothing", "both clients"])
@pytest.mark.parametrize("closed_outside", [False, True])
async def test_clients_that_close_each_other_end(
    *, closed_by_method: str, closed_by_callback: str, closed_outside: bool
) -> None:
    clients: list[WebSocketRpcClient] = []
    connected = asyncio.Event()
    started = asyncio.Semaphore(0)

    class Closing(RpcMethodsBase):
        def __init__(self, target: int) -> None:
            self.target = target

        async def stop(self) -> None:
            started.release()
            await clients[self.target].close()

    async def close_both(_channel: RpcChannel) -> None:
        for client in clients:
            await client.close()

    async def answer(ws: ServerConnection) -> None:
        await answer_ping(ws)
        await connected.wait()
        await ws.send('{"request":{"method":"stop"}}')
        await ws.wait_closed()

    async with rpc_peer(answer) as uri:
        clients += [
            WebSocketRpcClient(
                uri,
                Closing(target if closed_by_method == "own client" else 1 - target),
                on_disconnect=[close_both] if closed_by_callback == "both clients" else [],
                retry_config=False,
                websocket_client_handler_cls=SlowlyClosing,
            )
            for target in range(2)
        ]
        before = asyncio.all_tasks()
        for client in clients:
            await client.__aenter__()
        connected.set()
        for _ in clients:
            await started.acquire()
        closes = [asyncio.create_task(client.close()) for client in clients if closed_outside]
        # These include the tasks of the server, which end when it sees the connections close.
        tasks = asyncio.all_tasks() - before
        _, pending = await asyncio.wait([*tasks, *closes], timeout=2)
        assert pending == set()
