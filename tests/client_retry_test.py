from __future__ import annotations

import asyncio
import sys
from typing import TYPE_CHECKING, Any

import pytest
from tenacity import retry_if_exception, stop_after_attempt, wait_none
from websockets.exceptions import InvalidURI

from fastapi_websocket_rpc import (
    ProxyEnabledWebSocketClientHandler,
    WebSocketRpcClient,
    WebSocketsClientHandler,
)

if TYPE_CHECKING:
    from collections.abc import Callable

    Handler = type[WebSocketsClientHandler | ProxyEnabledWebSocketClientHandler]

UNUSED = "ws://127.0.0.1:1/ws"
both_handlers = pytest.mark.parametrize(
    "handler", [WebSocketsClientHandler, ProxyEnabledWebSocketClientHandler]
)
# The default one, one without a predicate, and one that retries everything.
retry_configs = pytest.mark.parametrize(
    "retry_config",
    [
        {**WebSocketRpcClient.DEFAULT_RETRY_CONFIG, "wait": wait_none()},
        {"wait": wait_none()},
        {"wait": wait_none(), "retry": retry_if_exception(lambda _error: True)},
    ],
)


@both_handlers
@pytest.mark.parametrize(
    "uri", ["http://127.0.0.1:1", "not a uri", "ws://", "ws://127.0.0.1:99999", "ws://[::1"]
)
async def test_invalid_uri_ends_the_attempts(handler: Handler, uri: str) -> None:
    client = WebSocketRpcClient(
        uri, retry_config={"wait": wait_none()}, websocket_client_handler_cls=handler
    )
    with pytest.raises(InvalidURI):
        async with asyncio.timeout(1):
            await client.__aenter__()


@retry_configs
async def test_unknown_connection_option_ends_the_attempts(retry_config: dict[str, Any]) -> None:
    client = WebSocketRpcClient(UNUSED, retry_config=retry_config, extra_headers={})
    with pytest.raises(TypeError, match="extra_headers"):
        async with asyncio.timeout(1):
            await client.__aenter__()


@retry_configs
async def test_missing_extra_ends_the_attempts(
    monkeypatch: pytest.MonkeyPatch, retry_config: dict[str, Any]
) -> None:
    monkeypatch.setitem(sys.modules, "websocket", None)
    client = WebSocketRpcClient(
        UNUSED,
        retry_config=retry_config,
        websocket_client_handler_cls=ProxyEnabledWebSocketClientHandler,
    )
    with pytest.raises(RuntimeError, match="Install"):
        async with asyncio.timeout(1):
            await client.__aenter__()


async def _always(_state: object) -> bool:
    return True


@both_handlers
@pytest.mark.parametrize("retry", [lambda state: state.outcome.exception(), _always])
async def test_any_tenacity_predicate_can_ask_for_another_attempt(
    caplog: pytest.LogCaptureFixture, handler: Handler, retry: Callable[[Any], Any]
) -> None:
    client = WebSocketRpcClient(
        UNUSED,
        retry_config={
            "retry": retry,
            "stop": stop_after_attempt(3),
            "wait": wait_none(),
            "reraise": True,
        },
        websocket_client_handler_cls=handler,
    )
    with pytest.raises(ConnectionRefusedError):
        await client.__aenter__()
    assert len(caplog.records) == 3
