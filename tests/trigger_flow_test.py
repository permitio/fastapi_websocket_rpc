from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING

import pytest
from fastapi import FastAPI

from fastapi_websocket_rpc import RpcMethodsBase, WebSocketRpcClient, WebsocketRPCEndpoint

if TYPE_CHECKING:
    from fastapi_websocket_rpc import RpcChannel
    from tests.conftest import Server


@pytest.mark.parametrize("on_connect", [True, False])
async def test_callback_flow(run_server: Server, *, on_connect: bool) -> None:
    woke_up = asyncio.get_running_loop().create_future()

    class ServerMethods(RpcMethodsBase):
        async def register_wake_up_call(self, name: str) -> None:
            await self.channel.other.wake_up(message="wake up", name=name)

    class ClientMethods(RpcMethodsBase):
        async def wake_up(self, message: str, name: str) -> None:
            woke_up.set_result((message, name))

    async def register(channel: RpcChannel) -> None:
        await channel.other.register_wake_up_call(name="client")

    app = FastAPI()
    WebsocketRPCEndpoint(ServerMethods()).register_route(app)
    async with (
        run_server(app) as uri,
        WebSocketRpcClient(
            uri,
            ClientMethods(),
            retry_config=False,
            on_connect=[register] if on_connect else None,
        ) as client,
    ):
        if not on_connect:
            await register(client.channel)
        assert await asyncio.wait_for(woke_up, 3) == ("wake up", "client")
