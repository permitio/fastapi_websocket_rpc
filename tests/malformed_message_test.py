from __future__ import annotations

import asyncio
import json
import logging
from typing import TYPE_CHECKING

import pytest
from fastapi import FastAPI
from pydantic import ValidationError
from websockets.asyncio.client import connect
from websockets.asyncio.server import serve
from websockets.exceptions import ConnectionClosed

from fastapi_websocket_rpc import (
    RpcChannelClosedException,
    RpcMethodsBase,
    RpcRefusedError,
    RpcUtilityMethods,
    WebSocketRpcClient,
    WebsocketRPCEndpoint,
)

if TYPE_CHECKING:
    from websockets.asyncio.server import ServerConnection

    from fastapi_websocket_rpc import RpcChannel
    from tests.conftest import Server

REFUSAL = (1008, "a message is not an RPC message")
MALFORMED = {
    "invalid JSON": "{",
    "empty": "",
    "null": "null",
    "list": "[]",
    "text": '"hello"',
    "too deep": "[" * 1_000_000,
    "long number": "1" * 5_000,
    "request without a method": '{"request":{}}',
    "method that is no text": '{"request":{"method":1}}',
    "response without a result": '{"response":{"call_id":"1"}}',
    "binary frame": b'{"request":{"method":"_ping_"}}',
    "binary frame that is no text": b"\xff",
}


def _warnings(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [record.getMessage() for record in caplog.records if record.levelno >= logging.WARNING]


@pytest.mark.parametrize("message", MALFORMED.values(), ids=MALFORMED.keys())
async def test_server_refuses_a_malformed_message(
    run_server: Server, caplog: pytest.LogCaptureFixture, message: str | bytes
) -> None:
    errors: list[Exception] = []

    async def on_error(_channel: RpcChannel, error: Exception) -> None:
        errors.append(error)

    app = FastAPI()
    WebsocketRPCEndpoint(on_error=[on_error]).register_route(app)
    async with run_server(app) as uri, connect(uri) as peer:
        await peer.send(message)
        await asyncio.wait_for(peer.wait_closed(), 3)
        assert (peer.close_code, peer.close_reason) == REFUSAL
    assert [isinstance(error, ValueError) for error in errors] == [True]
    assert _warnings(caplog) == ["RPC connection refused (1008): 'a message is not an RPC message'"]


async def test_values_of_a_peer_are_not_interpreted(run_server: Server) -> None:
    class Echo(RpcMethodsBase):
        async def echo(self, value: object) -> object:
            return value

    app = FastAPI()
    WebsocketRPCEndpoint(Echo()).register_route(app)
    many_hosts = "s" * 40_000 + "://" + ",".join(["h"] * 20_000)
    async with run_server(app) as uri, WebSocketRpcClient(uri, RpcMethodsBase()) as client:
        async with asyncio.timeout(1):
            for value in ["1e3000000", many_hosts, {"call_id": 1, "result": "x"}]:
                assert (await client.other.echo(value=value)).result == value


async def test_flood_of_malformed_messages_gives_one_log_line(
    run_server: Server, caplog: pytest.LogCaptureFixture
) -> None:
    errors: list[Exception] = []

    async def on_error(_channel: RpcChannel, error: Exception) -> None:
        errors.append(error)
        await asyncio.sleep(0.05)

    app = FastAPI()
    WebsocketRPCEndpoint(on_error=[on_error]).register_route(app)
    async with run_server(app) as uri, connect(uri) as peer:
        try:
            for number in range(1000):
                await peer.send(json.dumps({"request": number}))
        except ConnectionClosed:
            pass
        await asyncio.wait_for(peer.wait_closed(), 3)
        assert (peer.close_code, peer.close_reason) == REFUSAL
    assert [type(error) for error in errors] == [ValidationError]
    assert len(_warnings(caplog)) == 1


async def test_error_callback_cannot_wait_for_the_refused_peer(run_server: Server) -> None:
    outcome: asyncio.Future[Exception | None] = asyncio.Future()

    async def on_error(channel: RpcChannel, _error: Exception) -> None:
        try:
            await channel.other.explain()
        except Exception as error:
            outcome.set_result(error)
            raise

    app = FastAPI()
    WebsocketRPCEndpoint(on_error=[on_error]).register_route(app)
    async with run_server(app) as uri, connect(uri) as peer:
        await peer.send("{")
        await asyncio.wait_for(peer.wait_closed(), 3)
        assert (peer.close_code, peer.close_reason) == REFUSAL
    assert isinstance(await outcome, RpcChannelClosedException)


@pytest.mark.parametrize("message", ["{", '{"request":{"method":1}}', "null"])
async def test_client_refuses_a_malformed_message(
    caplog: pytest.LogCaptureFixture, message: str
) -> None:
    ended: asyncio.Future[tuple[int | None, str | None]] = asyncio.Future()

    async def handler(peer: ServerConnection) -> None:
        ping = json.loads(await peer.recv())["request"]
        response = {"result": "pong", "result_type": "str", "call_id": ping["call_id"]}
        await peer.send(json.dumps({"response": response}))
        await peer.recv()
        await peer.send(message)
        await peer.wait_closed()
        ended.set_result((peer.close_code, peer.close_reason))

    async with serve(handler, "127.0.0.1", 0) as server:
        port = next(iter(server.sockets)).getsockname()[1]
        async with WebSocketRpcClient(f"ws://127.0.0.1:{port}", retry_config=False) as client:
            with pytest.raises(RpcChannelClosedException):
                await client.other.anything()
            with pytest.raises(RpcRefusedError):
                await client.wait_on_reader()
            assert (client.channel.close_code, client.channel.close_reason) == REFUSAL
        assert await asyncio.wait_for(ended, 3) == REFUSAL
    assert len(_warnings(caplog)) == 1


async def test_messages_of_newer_peers_stay_valid(run_server: Server) -> None:
    app = FastAPI()
    WebsocketRPCEndpoint(RpcUtilityMethods()).register_route(app)
    request = {
        "method": "echo",
        "arguments": {"text": "hello"},
        "call_id": "1",
        "deadline": 5,
    }
    async with run_server(app) as uri, connect(uri) as peer:
        await peer.send('{"notice":{"kind":"added later"}}')
        await peer.send(json.dumps({"request": request, "trace": "abc"}))
        assert json.loads(await asyncio.wait_for(peer.recv(), 3))["response"] == {
            "result": "hello",
            "result_type": "str",
            "call_id": "1",
        }
