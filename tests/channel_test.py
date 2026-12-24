from __future__ import annotations

import asyncio

import pytest
from pydantic import ValidationError
from typing_extensions import override

from fastapi_websocket_rpc import RpcChannel, RpcMethodsBase
from fastapi_websocket_rpc.rpc_channel import (
    RpcChannelClosedException,
    RpcPromise,
    RpcRefusedError,
    UnknownMethodException,
)
from fastapi_websocket_rpc.rpc_methods import NoResponse
from fastapi_websocket_rpc.schemas import RpcMessage, RpcRequest, RpcResponse
from fastapi_websocket_rpc.simplewebsocket import SimpleWebSocket


class Socket(SimpleWebSocket[RpcMessage, object]):
    def __init__(self) -> None:
        self.sent: list[RpcMessage] = []

    @override
    async def connect(self, uri: str, **connect_kwargs: object) -> None:
        pass

    @override
    async def send(self, msg: RpcMessage) -> None:
        self.sent.append(msg)

    @override
    async def recv(self) -> object | None:
        return None

    @override
    async def close(self, code: int = 1000, reason: str = "") -> None:
        pass


async def test_waiter_timeout_and_cancellation_cleanup() -> None:
    channel = RpcChannel(RpcMethodsBase(), Socket(), default_response_timeout=0.01)
    with pytest.raises(TimeoutError):
        await channel.call("echo")
    assert channel.requests == {}
    promise = await channel.async_call("echo", call_id="first")
    assert channel.get_saved_promise("first") == promise
    with pytest.raises(ValueError, match="already pending"):
        await channel.async_call("echo", call_id="first")
    waiter = asyncio.create_task(channel.wait_for_response(promise, timeout=None))
    await asyncio.sleep(0)
    waiter.cancel()
    with pytest.raises(asyncio.CancelledError):
        await waiter
    assert channel.requests == {}
    await channel.on_response(RpcResponse(result="late", result_type="str", call_id="first"))
    assert channel.responses == {}


async def test_closed_channel_wakes_callers() -> None:
    channel = RpcChannel(RpcMethodsBase(), Socket())
    pending = await channel.async_call("echo")
    await channel.close()
    with pytest.raises(RpcChannelClosedException, match="closed before"):
        await channel.wait_for_response(pending)
    with pytest.raises(RpcChannelClosedException, match="closed channel"):
        await channel.async_call("echo")
    assert not channel.requests


async def test_send_error_cleans_pending_call() -> None:
    class BrokenSocket(Socket):
        @override
        async def send(self, msg: RpcMessage) -> None:
            raise ConnectionError("Connection lost")

    channel = RpcChannel(RpcMethodsBase(), BrokenSocket())
    with pytest.raises(ConnectionError, match="Connection lost"):
        await channel.async_call("echo")
    assert channel.requests == {}


async def test_reply_before_send_returns() -> None:
    class ImmediateSocket(Socket):
        @override
        async def send(self, msg: RpcMessage) -> None:
            assert msg.request is not None
            await channel.on_response(
                RpcResponse(result="early", result_type="str", call_id=msg.request.call_id)
            )

    channel = RpcChannel(RpcMethodsBase(), ImmediateSocket(), default_response_timeout=0.1)
    assert (await channel.call("echo")).result == "early"


async def test_invalid_and_private_requests() -> None:
    class Methods(RpcMethodsBase):
        async def ignore(self) -> type[NoResponse]:
            return NoResponse

    errors: list[Exception] = []
    transport = Socket()
    channel = RpcChannel(Methods(), transport)

    async def capture_error(_channel: RpcChannel, error: Exception) -> None:
        errors.append(error)

    channel.register_error_handler([capture_error])
    await channel.on_message({"request": {"method": "ignore", "arguments": None}})
    await channel.on_message({"request": {"method": "_set_channel_"}})
    assert transport.sent == []
    with pytest.raises(UnknownMethodException):
        await channel.on_message({"request": {"method": "unknown"}})
    assert isinstance(errors[0], UnknownMethodException)
    assert (channel.isClosed(), channel.close_code) == (True, 1008)
    with pytest.raises(ValueError, match="requires a call ID"):
        RpcPromise(RpcRequest(method="echo"))
    with pytest.raises(RuntimeError, match="sync_channel_id"):
        await channel.get_other_channel_id()


async def test_malformed_message_closes_the_channel() -> None:
    errors: list[Exception] = []
    channel = RpcChannel(RpcMethodsBase(), Socket())

    async def capture_error(_channel: RpcChannel, error: Exception) -> None:
        errors.append(error)

    channel.register_error_handler([capture_error])
    with pytest.raises(RpcRefusedError, match="not an RPC message"):
        await channel.on_message({"request": {"method": 123}})
    assert [type(error) for error in errors] == [ValidationError]
    assert (channel.close_code, channel.close_reason) == (
        1008,
        "a message is not an RPC message",
    )
