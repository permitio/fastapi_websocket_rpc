from __future__ import annotations

from typing import TYPE_CHECKING

import pytest
from fastapi import FastAPI, Response, WebSocket
from tenacity import stop_after_attempt, wait_none
from websocket import WebSocketBadStatusException, WebSocketException
from websockets.asyncio.server import serve
from websockets.datastructures import Headers
from websockets.exceptions import InvalidStatus
from websockets.http11 import Response as HandshakeResponse

from fastapi_websocket_rpc import (
    ProxyEnabledWebSocketClientHandler,
    WebSocketRpcClient,
    WebsocketRPCEndpoint,
    WebSocketsClientHandler,
)

if TYPE_CHECKING:
    from websockets.asyncio.server import ServerConnection
    from websockets.http11 import Request

    from tests.conftest import Server

ATTEMPTS = 3


@pytest.mark.parametrize("handler", [WebSocketsClientHandler, ProxyEnabledWebSocketClientHandler])
@pytest.mark.parametrize(("status", "attempts"), [(401, 1), (403, 1), (500, ATTEMPTS)])
async def test_refused_handshake_is_retried_unless_unauthorized(
    run_server: Server,
    caplog: pytest.LogCaptureFixture,
    handler: type[WebSocketsClientHandler | ProxyEnabledWebSocketClientHandler],
    status: int,
    attempts: int,
) -> None:
    refused = 0
    app = FastAPI()

    @app.websocket("/ws")
    async def refuse(websocket: WebSocket) -> None:
        nonlocal refused
        refused += 1
        await websocket.send_denial_response(Response(status_code=status))

    retry_config = {
        **WebSocketRpcClient.DEFAULT_RETRY_CONFIG,
        "wait": wait_none(),
        "stop": stop_after_attempt(ATTEMPTS),
    }
    async with run_server(app) as uri:
        client = WebSocketRpcClient(
            uri, retry_config=retry_config, websocket_client_handler_cls=handler
        )
        with pytest.raises((InvalidStatus, WebSocketBadStatusException)):
            await client.__aenter__()
    assert refused == attempts
    messages = [
        record.getMessage() for record in caplog.records if record.name.startswith("fastapi_ws_rpc")
    ]
    assert len(messages) == attempts
    assert all(f"HTTP {status}" in message for message in messages)


async def test_websocket_client_follows_a_redirect_only_on_request() -> None:
    arrived = 0

    async def handler(peer: ServerConnection) -> None:
        nonlocal arrived
        arrived += 1
        await peer.wait_closed()

    async with serve(handler, "127.0.0.1", 0) as target:
        location = f"ws://127.0.0.1:{next(iter(target.sockets)).getsockname()[1]}/"

        def redirect(_connection: ServerConnection, _request: Request) -> HandshakeResponse:
            return HandshakeResponse(302, "Found", Headers(Location=location))

        async with serve(handler, "127.0.0.1", 0, process_request=redirect) as origin:
            uri = f"ws://127.0.0.1:{next(iter(origin.sockets)).getsockname()[1]}/"
            with pytest.raises(WebSocketException):
                await ProxyEnabledWebSocketClientHandler().connect(uri)
            assert arrived == 0
            transport = ProxyEnabledWebSocketClientHandler()
            await transport.connect(uri, redirect_limit=1)
            await transport.close()
    assert arrived == 1


async def test_client_retries_by_default(
    run_server: Server, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setitem(WebSocketRpcClient.DEFAULT_RETRY_CONFIG, "wait", wait_none())
    attempts = 0
    app = FastAPI()
    endpoint = WebsocketRPCEndpoint()

    @app.websocket("/ws")
    async def refuse_first(websocket: WebSocket) -> None:
        nonlocal attempts
        attempts += 1
        if attempts < ATTEMPTS:
            await websocket.send_denial_response(Response(status_code=503))
        else:
            await endpoint.main_loop(websocket)

    async with run_server(app) as uri, WebSocketRpcClient(uri) as client:
        assert (await client.ping()).result == "pong"
    assert attempts == ATTEMPTS
