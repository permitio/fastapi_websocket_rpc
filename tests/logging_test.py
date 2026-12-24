from __future__ import annotations

import logging
import os
import subprocess
import sys
from typing import TYPE_CHECKING

import pytest
from fastapi import FastAPI
from loguru import logger
from typing_extensions import override
from websockets.asyncio.client import connect
from websockets.exceptions import ConnectionClosedError, InvalidURI

from fastapi_websocket_rpc import (
    ProxyEnabledWebSocketClientHandler,
    RpcMethodsBase,
    WebSocketRpcClient,
    WebsocketRPCEndpoint,
    WebSocketsClientHandler,
)
from fastapi_websocket_rpc.logger import (
    ENV_VAR,
    LoggingConfig,
    LoggingModes,
    get_logger,
    logging_config,
)
from fastapi_websocket_rpc.utils import gen_uid

if TYPE_CHECKING:
    from collections.abc import Generator

    from fastapi_websocket_rpc import RpcChannel
    from tests.conftest import Server


@pytest.fixture
def namespace(monkeypatch: pytest.MonkeyPatch) -> Generator[logging.Logger]:
    """Give the logger of the package as in a new process, where no mode was selected yet."""
    monkeypatch.delenv(ENV_VAR, raising=False)
    monkeypatch.setattr("fastapi_websocket_rpc.logger.logging_config", LoggingConfig())
    logger = logging.getLogger("fastapi_ws_rpc")
    handlers, level, propagate = logger.handlers, logger.level, logger.propagate
    logger.handlers = []
    yield logger
    logger.handlers, logger.propagate = handlers, propagate
    logger.setLevel(level)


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


@pytest.mark.parametrize("mode", [None, LoggingModes.SIMPLE, LoggingModes.LOGURU])
def test_mode_without_configuration_keeps_the_configuration_of_the_application(
    namespace: logging.Logger, mode: LoggingModes | None
) -> None:
    handler = logging.NullHandler()
    namespace.addHandler(handler)
    namespace.setLevel(logging.ERROR)
    namespace.propagate = False
    if mode is not None:
        LoggingConfig().set_mode(mode)
    get_logger("test")
    assert namespace.handlers == [handler]
    assert namespace.level == logging.ERROR
    assert not namespace.propagate


@pytest.mark.parametrize("mode", [LoggingModes.UVICORN, LoggingModes.NO_LOGS])
def test_simple_mode_undoes_the_mode_before(
    namespace: logging.Logger, caplog: pytest.LogCaptureFixture, mode: LoggingModes
) -> None:
    config = LoggingConfig()
    config.set_mode(mode, logging.ERROR)
    config.set_mode(LoggingModes.SIMPLE)
    logging.getLogger("fastapi_ws_rpc.test").warning("visible")
    assert namespace.handlers == []
    assert caplog.messages == ["visible"]


# The Gunicorn worker of Uvicorn sets the handlers of uvicorn.error alone.
@pytest.mark.parametrize("name", ["uvicorn", "uvicorn.error"])
@pytest.mark.usefixtures("namespace")
def test_uvicorn_mode_uses_handlers_that_uvicorn_adds_later(
    monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    messages: list[str] = []

    class Handler(logging.Handler):
        @override
        def emit(self, record: logging.LogRecord) -> None:
            messages.append(record.getMessage())

    LoggingConfig().set_mode(LoggingModes.UVICORN)
    monkeypatch.setattr(logging.getLogger(name), "handlers", [Handler()])
    logging.getLogger("fastapi_ws_rpc.test").info("visible")
    logging.getLogger("fastapi_ws_rpc.test").debug("below the level")
    assert messages == ["visible"]


@pytest.mark.usefixtures("namespace")
def test_uvicorn_mode_without_uvicorn_uses_the_root_logger(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(logging.getLogger("uvicorn"), "handlers", [])
    LoggingConfig().set_mode(LoggingModes.UVICORN)
    logging.getLogger("fastapi_ws_rpc.test").info("visible")
    assert caplog.messages == ["visible"]


def test_loguru_mode_without_loguru_fails_when_selected(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(sys.modules, "loguru", None)
    config = LoggingConfig()
    config.set_mode(LoggingModes.SIMPLE)
    with pytest.raises(RuntimeError, match=r"fastapi-websocket-rpc\[loguru\]"):
        config.set_mode(LoggingModes.LOGURU)
    assert config.get_mode() == LoggingModes.SIMPLE


def test_loguru_setting_without_loguru_fails_at_import() -> None:
    script = "import sys; sys.modules['loguru'] = None; import fastapi_websocket_rpc"
    process = subprocess.run(  # noqa: S603 - the command is fixed.
        [sys.executable, "-c", script],
        env={**os.environ, ENV_VAR: "LOGURU"},
        capture_output=True,
        text=True,
        check=False,
    )
    assert process.returncode == 1
    assert "Install fastapi-websocket-rpc[loguru]" in process.stderr
