from __future__ import annotations

import logging
from typing import TYPE_CHECKING

import pytest
from fastapi import FastAPI
from loguru import logger
from websockets.asyncio.client import connect
from websockets.exceptions import ConnectionClosedError, InvalidURI

from fastapi_websocket_rpc import (
    ProxyEnabledWebSocketClientHandler,
    RpcMethodsBase,
    WebSocketRpcClient,
    WebsocketRPCEndpoint,
    WebSocketsClientHandler,
)
from fastapi_websocket_rpc.logger import LoggingModes, get_logger, logging_config
from fastapi_websocket_rpc.utils import gen_uid

if TYPE_CHECKING:
    from fastapi_websocket_rpc import RpcChannel
    from tests.conftest import Server


@pytest.mark.parametrize("handler", [WebSocketsClientHandler, ProxyEnabledWebSocketClientHandler])
async def test_warning_reports_failure_without_connection_details(
    handler: type[WebSocketsClientHandler | ProxyEnabledWebSocketClientHandler],
    caplog: pytest.LogCaptureFixture,
) -> None:
    private = gen_uid()
    transport = handler()
    with pytest.raises(RuntimeError, match="connect"):
        await transport.send("test")
    uri = f"unsupported://host/path?key={private}"
    client = WebSocketRpcClient(uri, retry_config=False, websocket_client_handler_cls=handler)
    with pytest.raises((ValueError, InvalidURI)):
        await client.__aenter__()
    [record] = caplog.records
    assert record.levelno == logging.WARNING
    assert "RPC connection failed" in caplog.text
    assert private not in caplog.text


async def test_logging_can_switch_to_loguru_after_import(run_server: Server) -> None:
    private = gen_uid()
    errors: list[Exception] = []
    messages: list[str] = []

    class Methods(RpcMethodsBase):
        async def fail(self) -> None:
            raise RuntimeError(private)

    async def on_error(_channel: RpcChannel, error: Exception) -> None:
        errors.append(error)

    app = FastAPI()
    endpoint = WebsocketRPCEndpoint(Methods(), on_error=[on_error])
    endpoint.register_route(app)
    previous = logging_config.get_mode()
    sink = logger.add(messages.append, format="{message}")
    try:
        logging_config.set_mode(LoggingModes.LOGURU)
        async with run_server(app) as uri, connect(uri) as ws:
            await ws.send('{"request":{"method":"fail"}}')
            with pytest.raises(ConnectionClosedError):
                await ws.recv()
    finally:
        logger.remove(sink)
        logging_config.set_mode(previous)
    assert isinstance(errors[0], RuntimeError)
    assert str(errors[0]) == private
    assert any("RPC connection failed (RuntimeError)" in entry for entry in messages)
    assert all(private not in entry and "%s" not in entry for entry in messages)
    assert endpoint.manager.active_connections == []


def test_disabling_rpc_logs_preserves_other_loggers(caplog: pytest.LogCaptureFixture) -> None:
    previous = logging_config.get_mode()
    try:
        logging_config.set_mode(LoggingModes.UVICORN)
        logging_config.set_mode(LoggingModes.NO_LOGS)
        get_logger("test").warning("hidden")
        logging.getLogger("app").warning("visible")
    finally:
        logging_config.set_mode(previous)
    assert "visible" in caplog.text
    assert "hidden" not in caplog.text
