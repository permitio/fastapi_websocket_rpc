from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING

from fastapi import FastAPI

from fastapi_websocket_rpc import (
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
