from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING

import pytest
from fastapi import FastAPI, WebSocket
from typing_extensions import override
from websockets.asyncio.client import connect

from fastapi_websocket_rpc import (
    ConnectionManager,
    RpcUtilityMethods,
    WebSocketRpcClient,
    WebsocketRPCEndpoint,
)

if TYPE_CHECKING:
    from tests.conftest import Server


@pytest.mark.parametrize("accept_first", [True, False])
async def test_connection_is_accepted_once_and_disconnected_twice(
    run_server: Server, *, accept_first: bool
) -> None:
    manager = ConnectionManager()
    endpoint = WebsocketRPCEndpoint(RpcUtilityMethods(), manager=manager)
    app = FastAPI()
    tracked: list[int] = []

    async def count(_channel: object) -> None:
        tracked.append(len(manager.active_connections))

    endpoint.register_connect_handler([count])
    endpoint.register_disconnect_handler([count])

    @app.websocket("/ws")
    async def route(websocket: WebSocket) -> None:
        if accept_first:
            await websocket.accept()
        await endpoint.main_loop(websocket)
        manager.disconnect(websocket)
        manager.disconnect(websocket)

    async with run_server(app) as uri:
        async with WebSocketRpcClient(uri, retry_config=False) as client:
            assert (await client.other.echo(text="hello")).result == "hello"
        async with WebSocketRpcClient(uri, retry_config=False) as client:
            assert (await client.other.echo(text="again")).result == "again"
    assert tracked == [1, 0, 1, 0]
    assert manager.active_connections == []


async def test_disconnect_of_an_unknown_socket_keeps_the_others(run_server: Server) -> None:
    manager = ConnectionManager()
    app = FastAPI()

    @app.websocket("/ws")
    async def route(websocket: WebSocket) -> None:
        await manager.connect(websocket)
        manager.disconnect(WebSocket(websocket.scope, websocket.receive, websocket.send))
        await websocket.send_text(str(len(manager.active_connections)))
        manager.disconnect(websocket)
        await websocket.send_text(str(len(manager.active_connections)))
        await websocket.close()

    async with run_server(app) as uri, connect(uri) as ws:
        assert [message async for message in ws] == ["1", "0"]


async def test_disconnect_callbacks_run_when_the_manager_fails(run_server: Server) -> None:
    class Manager(ConnectionManager):
        @override
        def disconnect(self, websocket: WebSocket) -> None:
            raise RuntimeError("no such connection")

    ended = asyncio.Event()

    async def on_disconnect(_channel: object) -> None:
        ended.set()

    endpoint = WebsocketRPCEndpoint(manager=Manager(), on_disconnect=[on_disconnect])
    app = FastAPI()

    @app.websocket("/ws")
    async def route(websocket: WebSocket) -> None:
        with pytest.raises(RuntimeError, match="no such connection"):
            await endpoint.main_loop(websocket)

    async with run_server(app) as uri:
        async with WebSocketRpcClient(uri, retry_config=False):
            pass
        await asyncio.wait_for(ended.wait(), 3)
