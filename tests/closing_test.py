from __future__ import annotations

import asyncio
import gc
import logging
from inspect import getsourcelines
from runpy import run_path
from typing import TYPE_CHECKING, cast

import pytest
from fastapi import FastAPI
from pydantic import ValidationError
from typing_extensions import override
from websockets.asyncio.client import connect

from fastapi_websocket_rpc import (
    RpcChannel,
    RpcChannelClosedException,
    RpcException,
    RpcMethodsBase,
    RpcRefusedError,
    RpcUtilityMethods,
    WebSocketRpcClient,
    WebsocketRPCEndpoint,
    WebSocketsClientHandler,
)
from fastapi_websocket_rpc.rpc_methods import ProcessDetails
from fastapi_websocket_rpc.simplewebsocket import JsonSerializingWebSocket
from tests.channel_test import Socket

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable
    from pathlib import Path

    from websockets.asyncio.client import ClientConnection

    from tests.conftest import Server

PRIVATE = "detail for the operator only"


class Methods(RpcMethodsBase):
    async def refuse(self, reason: str, code: int = 1008) -> None:
        raise RpcRefusedError(reason, code)

    async def refuse_in_a_task_group(self) -> None:
        async with asyncio.TaskGroup() as tasks:
            tasks.create_task(self.refuse("no access"))

    async def fail(self) -> None:
        raise RuntimeError(PRIVATE)

    async def answer_with_the_wrong_type(self) -> int:
        return cast("int", cast("object", "text"))

    async def validate_an_argument(self, pid: object) -> str:
        return str(ProcessDetails.model_validate({"pid": pid}).pid)

    async def leave(self) -> None:
        await self.channel.close(4000, "bye")


def _warnings(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [
        record.getMessage()
        for record in caplog.records
        if record.name.startswith("fastapi_ws_rpc") and record.levelno >= logging.WARNING
    ]


async def _closed_with(ws: ClientConnection) -> tuple[int | None, str]:
    await asyncio.wait_for(ws.wait_closed(), 3)
    return ws.close_code, ws.close_reason or ""


def test_refusal_is_a_public_rpc_exception() -> None:
    error = RpcRefusedError("no access")
    assert isinstance(error, RpcException)
    assert (error.reason, error.code, str(error)) == ("no access", 1008, "no access")
    assert RpcRefusedError("later", 1013).code == 1013


@pytest.mark.parametrize(
    ("request_json", "expected"),
    [
        ('{"method":"refuse","arguments":{"reason":"no access"}}', (1008, "no access")),
        ('{"method":"refuse","arguments":{"reason":"later","code":1013}}', (1013, "later")),
        ('{"method":"refuse","arguments":{"reason":"no","code":403}}', (1011, "internal error")),
        ('{"method":"fail"}', (1011, "internal error")),
        ('{"method":"fail","arguments":{"wrong":1}}', (1011, "internal error")),
        ('{"method":"unknown"}', (1008, "The requested RPC method is not available.")),
        ('{"method":"leave"}', (4000, "bye")),
    ],
)
async def test_peer_and_callbacks_learn_why_the_connection_ended(
    run_server: Server,
    caplog: pytest.LogCaptureFixture,
    request_json: str,
    expected: tuple[int, str],
) -> None:
    ended: list[tuple[int | None, str | None]] = []

    async def on_disconnect(channel: RpcChannel) -> None:
        ended.append((channel.close_code, channel.close_reason))

    app = FastAPI()
    WebsocketRPCEndpoint(Methods(), on_disconnect=[on_disconnect]).register_route(app)
    async with run_server(app) as uri, connect(uri) as ws:
        await ws.send(f'{{"request":{request_json}}}')
        assert await _closed_with(ws) == expected
    assert ended == [expected]
    assert len(_warnings(caplog)) == (0 if expected[0] == 4000 else 1)
    assert PRIVATE not in caplog.text


async def test_validation_error_of_a_method_keeps_the_connection(
    run_server: Server, caplog: pytest.LogCaptureFixture
) -> None:
    errors: list[Exception] = []

    async def on_error(_channel: RpcChannel, error: Exception) -> None:
        errors.append(error)

    app = FastAPI()
    WebsocketRPCEndpoint(Methods(), on_error=[on_error]).register_route(app)
    expected = [
        "RPC method 'answer_with_the_wrong_type' sent no reply (ValidationError)",
        "RPC method 'validate_an_argument' sent no reply (ValidationError)",
    ]
    async with run_server(app) as uri:
        for connection in range(1, 3):
            async with WebSocketRpcClient(uri, retry_config=False) as client:
                for _ in range(3):
                    await client.channel.async_call("answer_with_the_wrong_type")
                    await client.channel.async_call("validate_an_argument", {"pid": PRIVATE})
                reply = await client.call("validate_an_argument", {"pid": 7}, timeout=3)
                assert reply.result == "7"
            assert _warnings(caplog) == expected * connection
    assert [type(error) for error in errors] == [ValidationError] * 12
    assert PRIVATE not in caplog.text


async def test_error_callback_can_refuse_after_a_validation_error(run_server: Server) -> None:
    async def on_error(_channel: RpcChannel, error: Exception) -> None:
        raise RpcRefusedError("invalid argument") from error

    app = FastAPI()
    WebsocketRPCEndpoint(Methods(), on_error=[on_error]).register_route(app)
    async with run_server(app) as uri, connect(uri) as ws:
        await ws.send('{"request":{"method":"validate_an_argument","arguments":{"pid":"x"}}}')
        assert await _closed_with(ws) == (1008, "invalid argument")


@pytest.mark.parametrize("reason", ["a" * 200, "é" * 100, "a" + "🙂" * 50, "\ud800" * 200])
async def test_long_reason_is_cut_on_a_character_boundary(run_server: Server, reason: str) -> None:
    async def refuse(_channel: RpcChannel) -> None:
        raise RpcRefusedError(reason)

    app = FastAPI()
    WebsocketRPCEndpoint(on_connect=[refuse]).register_route(app)
    async with run_server(app) as uri, connect(uri) as ws:
        code, received = await _closed_with(ws)
    assert code == 1008
    assert 119 < len(received.encode()) <= 123
    assert reason.encode(errors="replace").decode().startswith(received)


async def test_error_callback_can_choose_the_refusal(run_server: Server) -> None:
    async def on_error(_channel: RpcChannel, error: Exception) -> None:
        if isinstance(error, RuntimeError):
            raise RpcRefusedError("the quota is used up", 1013) from error

    app = FastAPI()
    WebsocketRPCEndpoint(Methods(), on_error=[on_error]).register_route(app)
    async with run_server(app) as uri, connect(uri) as ws:
        await ws.send('{"request":{"method":"fail"}}')
        assert await _closed_with(ws) == (1013, "the quota is used up")


async def test_broken_error_callback_keeps_the_original_refusal(
    run_server: Server, caplog: pytest.LogCaptureFixture
) -> None:
    async def on_error(_channel: RpcChannel, _error: Exception) -> None:
        raise RuntimeError(PRIVATE)

    app = FastAPI()
    WebsocketRPCEndpoint(Methods(), on_error=[on_error]).register_route(app)
    async with run_server(app) as uri, connect(uri) as ws:
        await ws.send('{"request":{"method":"refuse","arguments":{"reason":"no access"}}}')
        assert await _closed_with(ws) == (1008, "no access")
    assert PRIVATE not in caplog.text


async def test_warning_names_only_the_method_that_ended_the_connection(
    caplog: pytest.LogCaptureFixture,
) -> None:
    failed = asyncio.Event()

    class MalformedAfterFailure(Socket):
        def __init__(self) -> None:
            super().__init__()
            self.messages: list[object] = [{"request": {"method": "fail"}}, "malformed"]

        @override
        async def recv(self) -> object | None:
            if len(self.messages) == 1:
                await failed.wait()
            return self.messages.pop(0)

    async def on_error(_channel: RpcChannel, error: Exception) -> None:
        if isinstance(error, RuntimeError):
            failed.set()
            await asyncio.Event().wait()

    channel = RpcChannel(Methods(), MalformedAfterFailure())
    channel.register_error_handler([on_error])
    with pytest.raises(RpcRefusedError, match="not an RPC message"):
        await asyncio.wait_for(channel.serve(), 3)
    assert _warnings(caplog) == ["RPC connection refused (1008): 'a message is not an RPC message'"]


async def test_warning_names_the_method_that_an_error_callback_refused(
    caplog: pytest.LogCaptureFixture,
) -> None:
    async def on_error(_channel: RpcChannel, error: Exception) -> None:
        raise RpcRefusedError("invalid argument") from error

    channel = RpcChannel(Methods(), Socket())
    channel.register_error_handler([on_error])
    with pytest.raises(RpcRefusedError, match="invalid argument"):
        await channel.on_message(
            {"request": {"method": "validate_an_argument", "arguments": {"pid": "x"}}}
        )
    assert _warnings(caplog)[-1] == (
        "RPC connection refused (1008) in method 'validate_an_argument': 'invalid argument'"
    )


async def test_refusal_in_a_task_group_is_a_refusal() -> None:
    errors: list[Exception] = []

    async def on_error(_channel: RpcChannel, error: Exception) -> None:
        errors.append(error)

    channel = RpcChannel(Methods(), Socket())
    channel.register_error_handler([on_error])
    with pytest.raises(RpcRefusedError):
        await channel.on_message({"request": {"method": "refuse_in_a_task_group"}})
    assert (channel.close_code, channel.close_reason) == (1008, "no access")
    assert [type(error) for error in errors] == [RpcRefusedError]


async def test_code_that_no_close_frame_can_carry() -> None:
    channel = RpcChannel(RpcMethodsBase(), Socket())
    for code in (0, 403, 999, 1004, 1005, 1006, 1015, 2999, 5000):
        with pytest.raises(ValueError, match=str(code)):
            RpcRefusedError("no access", code)
        with pytest.raises(ValueError, match=str(code)):
            await channel.close(code)
    assert not channel.isClosed()


async def test_client_refuses_the_server_and_reports_the_error(run_server: Server) -> None:
    ended = asyncio.get_running_loop().create_future()

    class Provoker(RpcMethodsBase):
        async def provoke(self) -> None:
            await self.channel.async_call("refuse", {"reason": "not from you"})

    async def on_disconnect(channel: RpcChannel) -> None:
        ended.set_result((channel.close_code, channel.close_reason))

    app = FastAPI()
    WebsocketRPCEndpoint(Provoker(), on_disconnect=[on_disconnect]).register_route(app)
    async with (
        run_server(app) as uri,
        WebSocketRpcClient(uri, Methods(), retry_config=False) as client,
    ):
        await client.channel.async_call("provoke")
        with pytest.raises(RpcRefusedError, match="not from you"):
            await client.wait_on_reader()
        assert client.channel.isClosed()
        assert (client.channel.close_code, client.channel.close_reason) == (1008, "not from you")
        assert await asyncio.wait_for(ended, 3) == (1008, "not from you")


async def test_registered_callbacks_join_those_of_the_constructor(run_server: Server) -> None:
    events: list[str] = []

    def record(name: str) -> Callable[..., Awaitable[None]]:
        async def callback(*_args: object) -> None:
            events.append(name)

        return callback

    app = FastAPI()
    endpoint = WebsocketRPCEndpoint(
        Methods(),
        # A one-shot iterable must serve every connection.
        on_connect=iter([record("connect 1")]),
        on_disconnect=iter([record("disconnect 1")]),
        on_error=iter([record("error 1")]),
    )
    endpoint.register_connect_handler([record("connect 2")])
    endpoint.register_disconnect_handler([record("disconnect 2")])
    endpoint.register_error_handler([record("error 2")])
    endpoint.register_route(app)
    expected = ["connect 1", "connect 2", "error 1", "error 2", "disconnect 1", "disconnect 2"]
    async with run_server(app) as uri:
        for _ in range(2):
            async with connect(uri) as ws:
                await ws.send('{"request":{"method":"fail"}}')
                await _closed_with(ws)
    assert events == expected * 2


async def test_transport_properties_default_to_none_and_are_forwarded() -> None:
    class Ended(WebSocketsClientHandler):
        @property
        @override
        def close_code(self) -> int | None:
            return 1001

        @property
        @override
        def close_reason(self) -> str | None:
            return "restart"

    assert (Socket().close_code, Socket().close_reason) == (None, None)
    wrapped = JsonSerializingWebSocket(Ended())
    assert (wrapped.close_code, wrapped.close_reason) == (1001, "restart")
    channel = RpcChannel(RpcMethodsBase(), wrapped)
    assert (channel.close_code, channel.close_reason) == (None, None)
    await channel.on_disconnect()
    assert (channel.close_code, channel.close_reason) == (1001, "restart")


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        (RpcRefusedError("no access", 1013), (1013, "no access")),
        (RuntimeError(PRIVATE), (1011, "internal error")),
    ],
)
async def test_close_after_an_error_of_the_application(
    caplog: pytest.LogCaptureFixture, error: Exception, expected: tuple[int, str]
) -> None:
    channel = RpcChannel(RpcMethodsBase(), Socket())
    await channel.close_after(error)
    await channel.close_after(RuntimeError(PRIVATE))
    assert (channel.close_code, channel.close_reason) == expected
    assert len(_warnings(caplog)) == 1
    assert PRIVATE not in caplog.text


def _line(function: Callable[..., object]) -> str:
    _, first = getsourcelines(function)
    return f"tests/closing_test.py:{first + 1}"


@pytest.mark.parametrize(
    ("request_json", "expected"),
    [
        ('{"method":"fail"}', f"failed (RuntimeError) in method 'fail' at {_line(Methods.fail)}"),
        ('{"method":"fail","arguments":{"wrong":1}}', "failed (TypeError) in method 'fail'"),
        (
            '{"method":"refuse","arguments":{"reason":"no access"}}',
            "refused (1008) in method 'refuse': 'no access'",
        ),
        (
            f'{{"method":"{"x" * 200}"}}',
            f"refused (1008) in method '{'x' * 64}': 'The requested RPC method is not available.'",
        ),
    ],
)
async def test_warning_names_the_method_that_ended_the_connection(
    run_server: Server, caplog: pytest.LogCaptureFixture, request_json: str, expected: str
) -> None:
    app = FastAPI()
    WebsocketRPCEndpoint(Methods()).register_route(app)
    async with run_server(app) as uri, connect(uri) as ws:
        await ws.send(f'{{"request":{request_json}}}')
        await _closed_with(ws)
    assert _warnings(caplog) == [f"RPC connection {expected}"]


async def test_warnings_tell_which_callback_failed(
    run_server: Server, caplog: pytest.LogCaptureFixture
) -> None:
    async def fail(_channel: RpcChannel) -> None:
        raise RuntimeError(PRIVATE)

    app = FastAPI()
    WebsocketRPCEndpoint(on_connect=[fail], on_disconnect=[fail]).register_route(app)
    async with run_server(app) as uri, connect(uri) as ws:
        await _closed_with(ws)
    assert _warnings(caplog) == [
        f"RPC connection failed (RuntimeError) at {_line(fail)}",
        f"An RPC disconnect callback failed (RuntimeError) at {_line(fail)}",
    ]


async def test_error_of_a_call_has_the_close_code(run_server: Server) -> None:
    app = FastAPI()
    WebsocketRPCEndpoint(Methods()).register_route(app)
    async with run_server(app) as uri, WebSocketRpcClient(uri, retry_config=False) as client:
        with pytest.raises(RpcChannelClosedException, match=r"\(code 1013\)"):
            await client.call("refuse", {"reason": "later", "code": 1013}, timeout=3)


async def test_error_of_a_connection_attempt_has_the_close_code(run_server: Server) -> None:
    async def refuse(_channel: RpcChannel) -> None:
        raise RpcRefusedError("later", 1013)

    app = FastAPI()
    WebsocketRPCEndpoint(on_connect=[refuse]).register_route(app)
    async with run_server(app) as uri:
        with pytest.raises(RpcChannelClosedException, match=r"\(code 1013\)"):
            await WebSocketRpcClient(uri, retry_config=False).__aenter__()


async def test_failure_of_the_reader_is_reported_once(
    run_server: Server, caplog: pytest.LogCaptureFixture
) -> None:
    app = FastAPI()
    WebsocketRPCEndpoint(RpcUtilityMethods()).register_route(app)
    async with run_server(app) as uri:
        client = WebSocketRpcClient(uri, Methods(), retry_config=False)
        await client.__aenter__()
        [reader] = [task for task in asyncio.all_tasks() if ".reader" in str(task.get_coro())]
        await client.channel.async_call("call_me_back", {"method_name": "fail"})
        await asyncio.wait([reader], timeout=3)
        assert reader.done()
        del client, reader
        gc.collect()
        await asyncio.sleep(0)
    assert len(_warnings(caplog)) == 1
    assert "never retrieved" not in caplog.text
    assert PRIVATE not in caplog.text


@pytest.mark.parametrize("fails_in", ["application", "cancelled application", "pubsub"])
async def test_warning_looks_through_the_pubsub_package(
    caplog: pytest.LogCaptureFixture, tmp_path: Path, fails_in: str
) -> None:
    async def fail(_channel: RpcChannel) -> None:
        raise RuntimeError(PRIVATE)

    async def cancel(_channel: RpcChannel) -> None:
        raise asyncio.CancelledError(PRIVATE)

    callback, expected = {
        "application": (fail, f"(RuntimeError) at {_line(fail)}"),
        "cancelled application": (cancel, f"(LookupError) at {_line(cancel)}"),
        "pubsub": (None, "(TypeError) at fastapi_websocket_pubsub/client.py:5"),
    }[fails_in]
    package = tmp_path / "fastapi_websocket_pubsub"
    package.mkdir()
    (package / "client.py").write_text(
        "from asyncio import CancelledError\n"
        "def wrap(callback):\n"
        "    async def run(channel):\n"
        "        try:\n"
        "            await callback(channel)\n"
        "        except CancelledError as error:\n"
        "            raise LookupError from error\n"
        "    return run\n"
    )
    wrap = run_path(str(package / "client.py"))["wrap"]
    channel = RpcChannel(RpcMethodsBase(), Socket())
    channel.register_disconnect_handler([wrap(callback)])
    await channel.close()
    assert _warnings(caplog) == [f"An RPC disconnect callback failed {expected}"]


async def test_warning_has_the_line_of_a_callback_that_ended_as_cancelled(
    caplog: pytest.LogCaptureFixture,
) -> None:
    async def cancel(_channel: RpcChannel) -> None:
        raise asyncio.CancelledError

    channel = RpcChannel(RpcMethodsBase(), Socket())
    channel.register_disconnect_handler([cancel])
    await channel.close()
    assert _warnings(caplog) == [
        f"An RPC disconnect callback failed (RpcException) at {_line(cancel)}"
    ]


async def test_warning_for_code_without_a_file(caplog: pytest.LogCaptureFixture) -> None:
    channel = RpcChannel(RpcMethodsBase(), Socket())
    channel.register_disconnect_handler([eval("lambda channel: 1 / 0")])  # noqa: S307 - fixed text.
    await channel.close()
    assert _warnings(caplog) == [
        "An RPC disconnect callback failed (ZeroDivisionError) at <string>:1"
    ]
