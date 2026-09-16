"""
Connection failures must log above INFO (permitio/opal#711).

A failed connect is re-raised for the retry wrapper and logged only in the
handler, and the endpoint's catch-all around the receive loop was the only
record of a client that died mid-session. Both were INFO, so an operator
running at WARNING saw nothing.
"""
import logging
import sys

import pytest

from fastapi_websocket_rpc.logger import get_logger
from fastapi_websocket_rpc.websocket_rpc_client import WebSocketsClientHandler
from fastapi_websocket_rpc.websocket_rpc_endpoint import WebsocketRPCEndpoint


class _Capture(logging.Handler):
    """The library's loggers do not always propagate to root (UVICORN mode sets
    propagate=False), so attach directly instead of relying on caplog."""

    def __init__(self):
        super().__init__(level=logging.DEBUG)
        self.records = []

    def emit(self, record):
        self.records.append(record)


@pytest.fixture
def captured():
    handler = _Capture()
    root = logging.getLogger("fastapi_ws_rpc")
    root.addHandler(handler)
    previous = root.level
    root.setLevel(logging.DEBUG)
    yield handler.records
    root.removeHandler(handler)
    root.setLevel(previous)


@pytest.mark.asyncio
async def test_refused_connection_is_logged_as_a_warning(captured):
    # Port 1 has no listener; websockets raises before any handshake.
    handler = WebSocketsClientHandler()
    with pytest.raises(OSError):
        await handler.connect("ws://127.0.0.1:1/ws", open_timeout=5)
    failures = [r for r in captured if "refused" in r.getMessage() or "Connection failed" in r.getMessage()]
    assert failures, [r.getMessage() for r in captured]
    assert all(r.levelno >= logging.WARNING for r in failures), [
        (r.levelname, r.getMessage()) for r in failures]


class _Client:
    port = 54321


class _CrashingWebSocket:
    """A FastAPI WebSocket stand-in whose receive loop dies with a RuntimeError,
    the shape the endpoint's catch-all comment names."""
    client = _Client()

    async def accept(self):
        pass

    async def receive_text(self):
        raise RuntimeError('Cannot call "send" once a close message has been sent.')

    async def close(self, code=1000):
        pass


@pytest.mark.asyncio
async def test_a_client_that_dies_mid_session_is_logged_as_a_warning_with_its_cause(captured):
    endpoint = WebsocketRPCEndpoint()
    await endpoint.main_loop(_CrashingWebSocket())
    failures = [r for r in captured if "Client connection failed" in r.getMessage()]
    assert len(failures) == 1, [r.getMessage() for r in captured]
    record = failures[0]
    assert record.levelno == logging.WARNING
    assert "RuntimeError" in record.getMessage() and "close message" in record.getMessage()
    # the crashed socket is no longer tracked as active
    assert endpoint.manager.active_connections == []
