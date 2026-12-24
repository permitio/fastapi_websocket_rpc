from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from socket import socket
from typing import TYPE_CHECKING, Literal

import pytest
import uvicorn
from typing_extensions import override

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Callable
    from contextlib import AbstractAsyncContextManager

    from fastapi import FastAPI

    Server = Callable[..., AbstractAsyncContextManager[str]]


class PromptServer(uvicorn.Server):
    """Stop as soon as every connection ended. Uvicorn looks only ten times a second."""

    def __init__(self, config: uvicorn.Config) -> None:
        super().__init__(config)
        self.stop = asyncio.Event()

    @override
    async def main_loop(self) -> None:
        await self.on_tick(0)
        await self.stop.wait()

    @override
    async def shutdown(self, sockets: list[socket] | None = None) -> None:
        for server in self.servers:
            server.close()
        for connection in list(self.server_state.connections):
            connection.shutdown()
        while self.server_state.connections or self.server_state.tasks:  # noqa: ASYNC110 - no event.
            await asyncio.sleep(0.001)
        for server in self.servers:
            await server.wait_closed()


@asynccontextmanager
async def serve(
    app: FastAPI,
    ws: Literal["websockets", "websockets-sansio"] = "websockets-sansio",
    ws_max_size: int = 16 * 1024 * 1024,
    ws_ping_seconds: float = 20,
) -> AsyncGenerator[str, None]:
    config = uvicorn.Config(
        app,
        ws=ws,
        ws_max_size=ws_max_size,
        ws_ping_interval=ws_ping_seconds,
        ws_ping_timeout=ws_ping_seconds,
        log_config=None,
        lifespan="off",
    )
    server = PromptServer(config)
    with socket() as listener:
        listener.bind(("127.0.0.1", 0))
        task = asyncio.create_task(server.serve(sockets=[listener]))
        try:
            async with asyncio.timeout(5):
                while not server.started:
                    if task.done():
                        await task
                        pytest.fail("Test server stopped before accepting connections.")
                    await asyncio.sleep(0.001)
            yield f"ws://127.0.0.1:{listener.getsockname()[1]}/ws"
        finally:
            server.stop.set()
            await task


@pytest.fixture
def run_server() -> Server:
    return serve
