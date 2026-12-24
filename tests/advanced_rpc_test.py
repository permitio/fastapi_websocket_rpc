from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any

import pytest
from fastapi import FastAPI, WebSocket
from websockets.asyncio.client import connect
from websockets.exceptions import InvalidStatus

from fastapi_websocket_rpc import (
    NoResponse,
    RpcMethodsBase,
    RpcUtilityMethods,
    WebSocketRpcClient,
    WebsocketRPCEndpoint,
)

if TYPE_CHECKING:
    from fastapi_websocket_rpc import RpcChannel
    from tests.conftest import Server


async def test_recursive_rpc_calls(run_server: Server) -> None:
    class ServerMethods(RpcUtilityMethods):
        async def nested_echo(self, text: str) -> str:
            reply = await self.channel.other.echo(text=text)
            return str(reply.result)

    app = FastAPI()
    WebsocketRPCEndpoint(ServerMethods()).register_route(app)
    async with (
        run_server(app) as uri,
        WebSocketRpcClient(
            uri, RpcUtilityMethods(), retry_config=False, default_response_timeout=3
        ) as client,
    ):
        response = await client.other.nested_echo(text="nested")
        assert response.result == "nested"
        callback = await client.other.call_me_back(method_name="echo", args={"text": "callback"})
        # A subsequent nested round trip ensures the callback response was delivered.
        await client.other.nested_echo(text="synchronize")
        result = await client.other.get_response(call_id=callback.result)
        assert result.result["result"] == "callback"


async def test_server_can_await_peer_id_on_connect(run_server: Server) -> None:
    peer_id = asyncio.get_running_loop().create_future()

    async def on_connect(channel: RpcChannel) -> None:
        peer_id.set_result(await channel.get_other_channel_id())

    app = FastAPI()
    WebsocketRPCEndpoint(on_connect=[on_connect], rpc_channel_get_remote_id=True).register_route(
        app
    )
    async with run_server(app) as uri, WebSocketRpcClient(uri, retry_config=False) as client:
        assert await asyncio.wait_for(peer_id, 3) == client.channel.id


@pytest.mark.parametrize("route", ["registered", "main_loop"])
async def test_endpoint_limits_the_wait_of_a_server_method(run_server: Server, route: str) -> None:
    class SilentClient(RpcMethodsBase):
        async def never_answer(self) -> type[NoResponse]:
            return NoResponse

    class ServerMethods(RpcMethodsBase):
        async def ask_the_client(self) -> str:
            try:
                await self.channel.other.never_answer()
            except TimeoutError:
                return "gave up"
            return "answered"

    app = FastAPI()
    if route == "registered":
        WebsocketRPCEndpoint(ServerMethods(), default_response_timeout=0.05).register_route(app)
    else:
        endpoint = WebsocketRPCEndpoint(ServerMethods(), default_response_timeout=60)

        @app.websocket("/ws")
        async def serve(websocket: WebSocket) -> None:
            await endpoint.main_loop(websocket, default_response_timeout=0.05)

    async with (
        run_server(app) as uri,
        WebSocketRpcClient(
            uri, SilentClient(), retry_config=False, default_response_timeout=3
        ) as client,
    ):
        assert (await client.other.ask_the_client()).result == "gave up"


@pytest.mark.parametrize("name", ["methods", "socket", "sync_channel_id"])
async def test_main_loop_refuses_a_reserved_context_name(run_server: Server, name: str) -> None:
    endpoint = WebsocketRPCEndpoint()
    errors: list[str] = []
    app = FastAPI()

    @app.websocket("/ws")
    async def serve(websocket: WebSocket) -> None:
        try:
            await endpoint.main_loop(websocket, **{name: "value"})
        except TypeError as error:
            errors.append(str(error))

    async with run_server(app) as uri:
        with pytest.raises(InvalidStatus):
            await connect(uri)
    assert errors == [f"main_loop cannot use {name} as a context name. RpcChannel reserves it."]
    assert endpoint.manager.active_connections == []


async def test_connections_have_their_own_channel_and_context(run_server: Server) -> None:
    class ServerMethods(RpcMethodsBase):
        async def ask_your_name(self) -> str:
            return str((await self.channel.other.name()).result)

        async def context(self) -> dict[str, Any]:
            return self.channel.context

    class ClientMethods(RpcMethodsBase):
        def __init__(self, name: str) -> None:
            self._name = name

        async def name(self) -> str:
            return self._name

    app = FastAPI()
    endpoint = WebsocketRPCEndpoint(ServerMethods())

    @app.websocket("/ws/{client_id}")
    async def serve(websocket: WebSocket, client_id: str) -> None:
        await endpoint.main_loop(websocket, client_id, tenant=f"tenant of {client_id}")

    async with (
        run_server(app) as uri,
        WebSocketRpcClient(f"{uri}/a", ClientMethods("a"), retry_config=False) as first,
        WebSocketRpcClient(f"{uri}/b", ClientMethods("b"), retry_config=False) as second,
        asyncio.timeout(3),
    ):
        for name, client in (("a", first), ("b", second)):
            assert (await client.other.ask_your_name()).result == name
            context = (await client.other.context()).result
            assert context == {"client_id": name, "tenant": f"tenant of {name}"}
