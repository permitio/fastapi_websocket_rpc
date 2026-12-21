import logging
from typing import TYPE_CHECKING, Annotated

import pytest
from fastapi import Depends, FastAPI, Header, WebSocket, WebSocketException
from websockets.exceptions import InvalidStatus

from fastapi_websocket_rpc import RpcUtilityMethods, WebSocketRpcClient, WebsocketRPCEndpoint
from fastapi_websocket_rpc.utils import gen_uid

if TYPE_CHECKING:
    from tests.conftest import Server


async def test_header_auth_and_non_retryable_rejection(
    run_server: "Server", caplog: pytest.LogCaptureFixture
) -> None:
    expected = gen_uid()
    attempts = []

    async def authenticate(x_token: Annotated[str, Header()]) -> None:
        attempts.append(x_token)
        if x_token != expected:
            raise WebSocketException(code=1008)

    app = FastAPI()
    endpoint = WebsocketRPCEndpoint(RpcUtilityMethods())

    @app.websocket("/ws/{client_id}", dependencies=[Depends(authenticate)])
    async def route(websocket: WebSocket, client_id: str) -> None:
        await endpoint.main_loop(websocket, client_id)

    async with run_server(app) as uri:
        async with WebSocketRpcClient(
            f"{uri}/test", additional_headers={"X-Token": expected}
        ) as client:
            assert (await client.other.echo(text="accepted")).result == "accepted"
        rejected = gen_uid()
        with (
            caplog.at_level(logging.WARNING, logger="fastapi_ws_rpc"),
            pytest.raises(InvalidStatus) as caught,
        ):
            async with WebSocketRpcClient(
                f"{uri}/test?key={rejected}", additional_headers={"X-Token": rejected}
            ):
                pytest.fail("Unexpected successful connection.")
        assert caught.value.response.status_code == 403
        assert attempts == [expected, rejected]
        assert "InvalidStatus, HTTP 403" in caplog.text
        assert rejected not in caplog.text
