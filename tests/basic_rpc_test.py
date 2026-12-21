from __future__ import annotations

import asyncio
import os
from typing import TYPE_CHECKING

import pytest
from fastapi import FastAPI
from typing_extensions import override

from fastapi_websocket_rpc import (
    ProxyEnabledWebSocketClientHandler,
    RpcChannel,
    RpcUtilityMethods,
    WebSocketRpcClient,
    WebsocketRPCEndpoint,
    WebSocketsClientHandler,
)

if TYPE_CHECKING:
    from tests.conftest import Server


@pytest.mark.parametrize("handler", [WebSocketsClientHandler, ProxyEnabledWebSocketClientHandler])
async def test_rpc_round_trip(
    run_server: Server, handler: type[WebSocketsClientHandler | ProxyEnabledWebSocketClientHandler]
) -> None:
    app = FastAPI()
    endpoint = WebsocketRPCEndpoint(RpcUtilityMethods())
    endpoint.register_route(app)
    async with (
        run_server(app) as uri,
        WebSocketRpcClient(
            uri,
            retry_config=False,
            default_response_timeout=3,
            websocket_client_handler_cls=handler,
        ) as client,
    ):
        assert (await client.other.echo(text="hello")).result == "hello"
        assert (await client.ping()).result == "pong"
        response = await client.call("_get_channel_id_")
        assert response.result_type == "str"
        assert response.result != client.channel.id
        process = await client.other.get_process_details()
        assert process.result["pid"] == os.getpid()
        assert "cmd" in process.result
    assert endpoint.manager.active_connections == []


async def test_keep_alive_and_disconnect_notifications(run_server: Server) -> None:
    pinged = asyncio.Event()
    disconnected: list[RpcChannel] = []

    class Methods(RpcUtilityMethods):
        count = 0

        @override
        async def _ping_(self) -> str:
            self.count += 1
            if self.count == 2:
                pinged.set()
            return await super()._ping_()

    async def on_disconnect(channel: RpcChannel) -> None:
        disconnected.append(channel)

    app = FastAPI()
    WebsocketRPCEndpoint(Methods()).register_route(app)
    async with run_server(app) as uri:
        async with WebSocketRpcClient(
            uri, retry_config=False, keep_alive=0.01, on_disconnect=[on_disconnect]
        ) as client:
            await asyncio.wait_for(pinged.wait(), 3)
            assert not client.channel.isClosed()
        await client.close()
        assert await client.channel.wait_until_closed()
        assert disconnected == [client.channel]
