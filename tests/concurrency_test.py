from __future__ import annotations

import asyncio
from contextlib import suppress

import pytest
from typing_extensions import override

from fastapi_websocket_rpc import NoResponse, RpcChannel, RpcMethodsBase, RpcRefusedError
from tests.channel_test import Socket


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
