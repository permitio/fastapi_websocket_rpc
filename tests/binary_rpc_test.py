from __future__ import annotations

import os
from typing import TYPE_CHECKING

import pytest
from fastapi import FastAPI
from typing_extensions import override
from websockets.asyncio.client import connect

from fastapi_websocket_rpc import (
    RpcUtilityMethods,
    WebSocketFrameType,
    WebSocketRpcClient,
    WebsocketRPCEndpoint,
)
from fastapi_websocket_rpc.simplewebsocket import JsonSerializingWebSocket
from tests.client_lifecycle_test import both_handlers

if TYPE_CHECKING:
    from fastapi_websocket_rpc.schemas import RpcMessage
    from tests.client_lifecycle_test import Handler
    from tests.conftest import Server


class BinarySerializingWebSocket(JsonSerializingWebSocket):
    @override
    def _serialize(self, msg: RpcMessage) -> bytes:
        return msg.model_dump_json().encode()


@both_handlers
async def test_binary_rpc(run_server: Server, handler: Handler) -> None:
    app = FastAPI()
    WebsocketRPCEndpoint(
        RpcUtilityMethods(),
        frame_type=WebSocketFrameType.Binary,
        serializing_socket_cls=BinarySerializingWebSocket,
    ).register_route(app)
    async with (
        run_server(app) as uri,
        WebSocketRpcClient(
            uri,
            retry_config=False,
            serializing_socket_cls=BinarySerializingWebSocket,
            websocket_client_handler_cls=handler,
        ) as client,
    ):
        assert (await client.other.echo(text="こんにちは")).result == "こんにちは"
        assert (await client.other.get_process_details()).result["pid"] == os.getpid()


@pytest.mark.parametrize("socket_class", [JsonSerializingWebSocket, BinarySerializingWebSocket])
@pytest.mark.parametrize(
    ("frame_type", "expected"), [(WebSocketFrameType.Text, str), (WebSocketFrameType.Binary, bytes)]
)
async def test_frame_type_decides_the_frames_of_the_endpoint(
    run_server: Server,
    socket_class: type[JsonSerializingWebSocket],
    frame_type: WebSocketFrameType,
    expected: type,
) -> None:
    app = FastAPI()
    WebsocketRPCEndpoint(frame_type=frame_type, serializing_socket_cls=socket_class).register_route(
        app
    )
    ping = '{"request":{"method":"_ping_"}}'
    async with run_server(app) as uri, connect(uri) as peer:
        await peer.send(ping if expected is str else ping.encode())
        assert type(await peer.recv()) is expected
