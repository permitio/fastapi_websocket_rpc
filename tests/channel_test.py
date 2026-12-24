from __future__ import annotations

import asyncio
import functools
import gc
from typing import TYPE_CHECKING

import pytest
from pydantic import ValidationError
from typing_extensions import override

from fastapi_websocket_rpc import RpcChannel, RpcMethodsBase
from fastapi_websocket_rpc.rpc_channel import (
    RemoteValueError,
    RpcCaller,
    RpcChannelClosedException,
    RpcPromise,
    RpcRefusedError,
    UnknownMethodException,
)
from fastapi_websocket_rpc.rpc_methods import NoResponse
from fastapi_websocket_rpc.schemas import RpcMessage, RpcRequest, RpcResponse
from fastapi_websocket_rpc.simplewebsocket import SimpleWebSocket

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable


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


def _logged(function: Callable[..., Awaitable[int]]) -> Callable[..., Awaitable[int]]:
    @functools.wraps(function)
    async def wrapper(*args: object, **kwargs: object) -> int:
        return await function(*args, **kwargs)

    return wrapper


async def _add(first: int, second: int) -> int:
    return first + second


class _Adder:
    calls = 0

    def __init__(self, **_arguments: object) -> None:
        type(self).calls += 1

    async def __call__(self, second: int) -> int:
        type(self).calls += 1
        return second


class _Calculator(RpcMethodsBase):
    adder_class = _Adder

    def __init__(self) -> None:
        self.assigned = functools.partial(_add, 1)
        self.nested_partial = functools.partial(functools.partial(self.method), second=2)
        self.function = _double
        self.adder = _Adder()
        self.partial_adder = functools.partial(self.adder)
        self.partial_class = functools.partial(_Adder)

    async def method(self, second: int) -> int:
        return second + 1

    @_logged
    async def decorated(self, second: int) -> int:
        return second + 1

    @staticmethod
    async def static(second: int) -> int:
        return second + 1

    @classmethod
    async def of_class(cls, second: int) -> int:
        return second + 1

    bound_later = functools.partialmethod(method)


async def _double(second: int) -> int:
    return second + 1


@pytest.mark.parametrize(
    "name",
    [
        "method",
        "decorated",
        "static",
        "of_class",
        "bound_later",
        "assigned",
        "nested_partial",
        "function",
    ],
)
async def test_functions_and_methods_answer(name: str) -> None:
    transport = Socket()
    channel = RpcChannel(_Calculator(), transport)
    await channel.on_message({"request": {"method": name, "arguments": {"second": 2}}})
    assert [message.response.result for message in transport.sent if message.response] == [3]


@pytest.mark.parametrize("name", ["adder", "adder_class", "partial_adder", "partial_class"])
async def test_other_attributes_are_unknown_methods(name: str) -> None:
    channel = RpcChannel(_Calculator(), Socket())
    calls = _Adder.calls
    with pytest.raises(UnknownMethodException):
        await channel.on_message({"request": {"method": name, "arguments": {"second": 2}}})
    assert _Adder.calls == calls
    assert channel.close_code == 1008


@pytest.mark.parametrize("name", ["computed", "computed_once"])
async def test_property_is_an_unknown_method_and_does_not_run(name: str) -> None:
    runs: list[str] = []

    class Methods(RpcMethodsBase):
        @property
        def computed(self) -> Callable[..., Awaitable[int]]:
            runs.append("computed")
            return _double

        @functools.cached_property
        def computed_once(self) -> Callable[..., Awaitable[int]]:
            runs.append("computed_once")
            return _double

    channel = RpcChannel(Methods(), Socket())
    with pytest.raises(UnknownMethodException):
        await channel.on_message({"request": {"method": name, "arguments": {"second": 2}}})
    assert runs == []
    assert channel.close_code == 1008


async def test_methods_found_by_getattr_answer() -> None:
    class Methods(RpcMethodsBase):
        def __getattr__(self, name: str) -> Callable[..., Awaitable[int]]:
            if name != "found":
                raise AttributeError(name)
            return _double

    transport = Socket()
    channel = RpcChannel(Methods(), transport)
    await channel.on_message({"request": {"method": "found", "arguments": {"second": 2}}})
    assert [message.response.result for message in transport.sent if message.response] == [3]
    with pytest.raises(UnknownMethodException):
        await channel.on_message({"request": {"method": "missing"}})


async def test_caller_offers_only_the_methods_of_a_given_object() -> None:
    channel = RpcChannel(RpcMethodsBase(), Socket())
    caller = RpcCaller(channel, _Calculator())
    for name in ("method", "static", "assigned", "_ping_"):
        assert getattr(caller, name).method_name == name
    for name in ("missing", "channel", "adder", "_copy_"):
        assert not hasattr(caller, name)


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


async def test_call_without_a_timeout_outlives_the_default_one() -> None:
    channel = RpcChannel(RpcMethodsBase(), Socket(), default_response_timeout=0.01)
    calling = asyncio.create_task(channel.call("echo", timeout=None))
    await asyncio.sleep(0.05)
    [call_id] = channel.requests
    await channel.on_response(RpcResponse(result="late", result_type="str", call_id=call_id))
    assert (await asyncio.wait_for(calling, 3)).result == "late"


async def test_first_reply_to_a_call_counts() -> None:
    channel = RpcChannel(RpcMethodsBase(), Socket())
    promise = await channel.async_call("echo", call_id="1")
    for result in ("first", "second"):
        await channel.on_response(RpcResponse(result=result, result_type="str", call_id="1"))
    assert (await channel.wait_for_response(promise)).result == "first"


@pytest.mark.parametrize("channel_id", [None, "", 5])
async def test_invalid_id_of_the_peer_is_an_error(channel_id: object) -> None:
    channel = RpcChannel(RpcMethodsBase(), Socket(), sync_channel_id=True)
    await channel.on_connect()
    await asyncio.sleep(0)
    [call_id] = channel.requests
    await channel.on_response(RpcResponse(result=channel_id, result_type="str", call_id=call_id))
    with pytest.raises(RemoteValueError):
        await channel.get_other_channel_id()


async def test_unread_id_of_the_peer_is_no_unhandled_error(
    caplog: pytest.LogCaptureFixture,
) -> None:
    channel = RpcChannel(RpcMethodsBase(), Socket(), sync_channel_id=True)
    await channel.on_connect()
    await asyncio.sleep(0)
    assert len(channel.requests) == 1
    await channel.on_disconnect()
    await asyncio.sleep(0.01)
    del channel
    # asyncio reports an exception that nobody read when it collects the task.
    gc.collect()
    assert "never retrieved" not in caplog.text


def test_methods_need_a_channel_to_call_the_peer() -> None:
    with pytest.raises(RuntimeError, match="bound to a channel"):
        _ = RpcMethodsBase().channel


async def test_caller_offers_public_names_only() -> None:
    channel = RpcChannel(RpcMethodsBase(), Socket())
    assert channel.other.anything.method_name == "anything"
    assert channel.other._ping_.method_name == "_ping_"
    assert not hasattr(channel.other, "_private")
