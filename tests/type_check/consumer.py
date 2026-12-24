"""Public type contract for serving and calling RPC methods in an application."""

from typing import TYPE_CHECKING, Any, TypedDict, assert_type

from fastapi_websocket_rpc import (
    JsonSerializingWebSocket,
    NoResponse,
    OnConnectCallback,
    OnDisconnectCallback,
    OnErrorCallback,
    RpcChannel,
    RpcMessage,
    RpcMethodsBase,
    RpcRefusedError,
    RpcRequest,
    RpcResponse,
    WebSocketFrameType,
    WebSocketRpcClient,
    WebsocketRPCEndpoint,
)
from fastapi_websocket_rpc.rpc_channel import RpcPromise

if TYPE_CHECKING:
    from collections.abc import Mapping

    from fastapi import FastAPI, WebSocket


class Operands(TypedDict):
    a: int
    b: int


class Calculator(RpcMethodsBase):
    async def add(self, a: int, b: int) -> int:
        return a + b

    async def add_on_peer(self, a: int, b: int) -> int:
        assert_type(self.channel, RpcChannel)
        response = await self.channel.other.add(a=a, b=b)
        return int(response.result)

    async def refuse(self) -> None:
        raise RpcRefusedError("not allowed", code=1008)

    async def log(self) -> type[NoResponse]:
        return NoResponse


class CompactSocket(JsonSerializingWebSocket):
    """Change how messages are encoded."""


async def on_connect(channel: RpcChannel) -> None:
    if "user" not in channel.context:
        await channel.close(1008, "no user")
        return
    await channel.other.greet(name=channel.context["user"].name)


async def on_disconnect(channel: RpcChannel) -> None:
    assert_type(channel.close_code, int | None)
    assert_type(channel.close_reason, str | None)


async def on_error(channel: RpcChannel, error: Exception) -> None:
    await channel.close(1011, type(error).__name__)


connect_callbacks: list[OnConnectCallback] = [on_connect]
disconnect_callbacks: list[OnDisconnectCallback] = [on_disconnect]
error_callbacks: list[OnErrorCallback] = [on_error]


def serve(app: "FastAPI") -> None:
    endpoint = WebsocketRPCEndpoint(
        Calculator(),
        on_connect=[on_connect],
        on_disconnect=[on_disconnect],
        on_error=[on_error],
        frame_type=WebSocketFrameType.Binary,
        serializing_socket_cls=CompactSocket,
    )
    endpoint.register_route(app, "/ws")
    endpoint.register_connect_handler(connect_callbacks)
    endpoint.register_disconnect_handler(disconnect_callbacks)
    endpoint.register_error_handler(error_callbacks)

    @app.websocket("/users/{user}")
    async def connect(websocket: "WebSocket", user: str) -> None:
        await endpoint.main_loop(websocket, user=user)


async def call(uri: str) -> None:
    async with WebSocketRpcClient(
        uri,
        Calculator(),
        default_response_timeout=5,
        on_connect=[on_connect],
        on_disconnect=[on_disconnect],
        on_error=[on_error],
        keep_alive=10,
        additional_headers={"Authorization": "Bearer token"},
    ) as client:
        assert_type(client, WebSocketRpcClient)
        assert_type(client.channel, RpcChannel)
        assert_type(await client.other.add(a=1, b=2), RpcResponse[Any])
        assert_type(await client.call("add", {"a": 1, "b": 2}, timeout=None), RpcResponse[Any])
        promise = await client.channel.async_call("add", {"a": 1, "b": 2})
        assert_type(promise, RpcPromise)
        assert_type(await client.channel.wait_for_response(promise, timeout=1), RpcResponse[Any])


async def call_with_typed_arguments(
    client: WebSocketRpcClient,
    numbers: dict[str, int],
    read_only: "Mapping[str, int]",
    operands: Operands,
) -> None:
    await client.call("add", numbers)
    await client.call("add", read_only)
    await client.call("add", operands)
    await client.channel.call("add", numbers)
    await client.channel.async_call("add", numbers)


def add_callbacks(endpoint: WebsocketRPCEndpoint, channel: RpcChannel) -> None:
    for target in (endpoint, channel):
        target.register_connect_handler(callbacks=connect_callbacks)
        target.register_disconnect_handler(callbacks=disconnect_callbacks)
        target.register_error_handler(callbacks=error_callbacks)


async def send_without_a_channel(socket: JsonSerializingWebSocket) -> None:
    await socket.send(RpcMessage(request=RpcRequest(method="add", arguments={"a": 1, "b": 2})))
