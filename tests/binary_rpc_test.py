from __future__ import annotations

import os
from typing import TYPE_CHECKING, Any

import pytest
from fastapi import FastAPI
from typing_extensions import override
from websockets.asyncio.client import connect

from fastapi_websocket_rpc import (
    ProxyEnabledWebSocketClientHandler,
    RpcUtilityMethods,
    WebSocketFrameType,
    WebSocketRpcClient,
    WebsocketRPCEndpoint,
    WebSocketsClientHandler,
)
from fastapi_websocket_rpc.simplewebsocket import JsonSerializingWebSocket
from tests.client_lifecycle_test import rpc_peer

if TYPE_CHECKING:
    from websockets.asyncio.server import ServerConnection

    from fastapi_websocket_rpc.schemas import RpcMessage
    from tests.client_lifecycle_test import Handler
    from tests.conftest import Server


class BinarySerializingWebSocket(JsonSerializingWebSocket):
    @override
    def _serialize(self, msg: RpcMessage) -> bytes:
        return msg.model_dump_json().encode()


@pytest.mark.parametrize(
    ("handler", "options"),
    [
        (WebSocketsClientHandler, {}),
        (ProxyEnabledWebSocketClientHandler, {"frame_type": WebSocketFrameType.Binary}),
    ],
)
async def test_binary_rpc(run_server: Server, handler: Handler, options: dict[str, Any]) -> None:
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
            **options,
        ) as client,
    ):
        assert (await client.other.echo(text="こんにちは")).result == "こんにちは"
        assert (await client.other.get_process_details()).result["pid"] == os.getpid()


@pytest.mark.parametrize("message", ["é", "é".encode()])
@pytest.mark.parametrize(
    ("options", "expected"),
    [
        ({}, "é"),
        ({"frame_type": WebSocketFrameType.Text}, "é"),
        ({"frame_type": WebSocketFrameType.Binary}, "é".encode()),
    ],
)
async def test_frame_type_decides_the_frames_of_websocket_client(
    options: dict[str, WebSocketFrameType], expected: str | bytes, message: str | bytes
) -> None:
    async def echo(ws: ServerConnection) -> None:
        async for frame in ws:
            await ws.send(frame)

    transport = ProxyEnabledWebSocketClientHandler()
    async with rpc_peer(echo) as uri:
        await transport.connect(uri, **options)
        await transport.send(message)
        assert await transport.recv() == expected
        await transport.close()


@pytest.mark.parametrize("frame_type", WebSocketFrameType)
@pytest.mark.parametrize(
    ("socket_class", "expected"),
    [(JsonSerializingWebSocket, str), (BinarySerializingWebSocket, bytes)],
)
async def test_serialized_message_decides_the_frames_of_the_endpoint(
    run_server: Server,
    frame_type: WebSocketFrameType,
    socket_class: type[JsonSerializingWebSocket],
    expected: type,
) -> None:
    app = FastAPI()
    WebsocketRPCEndpoint(frame_type=frame_type, serializing_socket_cls=socket_class).register_route(
        app
    )
    ping = '{"request":{"method":"_ping_"}}'
    async with run_server(app) as uri, connect(uri) as peer:
        await peer.send(ping if frame_type == WebSocketFrameType.Text else ping.encode())
        assert type(await peer.recv()) is expected
