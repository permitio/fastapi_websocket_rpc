from __future__ import annotations

import os
from typing import TYPE_CHECKING

from fastapi import FastAPI
from typing_extensions import override

from fastapi_websocket_rpc import (
    RpcUtilityMethods,
    WebSocketFrameType,
    WebSocketRpcClient,
    WebsocketRPCEndpoint,
)
from fastapi_websocket_rpc.simplewebsocket import JsonSerializingWebSocket
from fastapi_websocket_rpc.utils import pydantic_serialize

if TYPE_CHECKING:
    from fastapi_websocket_rpc.schemas import RpcMessage
    from tests.conftest import Server


class BinarySerializingWebSocket(JsonSerializingWebSocket):
    @override
    def _serialize(self, msg: RpcMessage) -> bytes:
        return pydantic_serialize(msg).encode()


async def test_binary_rpc(run_server: Server) -> None:
    app = FastAPI()
    WebsocketRPCEndpoint(
        RpcUtilityMethods(),
        frame_type=WebSocketFrameType.Binary,
        serializing_socket_cls=BinarySerializingWebSocket,
    ).register_route(app)
    async with (
        run_server(app) as uri,
        WebSocketRpcClient(
            uri, retry_config=False, serializing_socket_cls=BinarySerializingWebSocket
        ) as client,
    ):
        assert (await client.other.echo(text="こんにちは")).result == "こんにちは"
        assert (await client.other.get_process_details()).result["pid"] == os.getpid()
