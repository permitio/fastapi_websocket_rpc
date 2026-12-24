from __future__ import annotations

import asyncio
from contextlib import suppress

from typing_extensions import override

from fastapi_websocket_rpc import RpcChannel, RpcMethodsBase
from fastapi_websocket_rpc.rpc_methods import NoResponse
from tests.channel_test import Socket


class LeavingPeer(Socket):
    """Deliver some requests, then leave when told to."""

    def __init__(self, *methods: str) -> None:
        super().__init__()
        self.requests = [{"request": {"method": method}} for method in methods]
        self.left = asyncio.Event()

    @override
    async def recv(self) -> object | None:
        if self.requests:
            return self.requests.pop(0)
        await self.left.wait()
        return None


class Methods(RpcMethodsBase):
    def __init__(self) -> None:
        self.started = asyncio.Event()
        self.events: list[str] = []

    async def ignore_cancellation(self) -> type[NoResponse]:
        self.started.set()
        with suppress(asyncio.CancelledError):
            await asyncio.Event().wait()
        return NoResponse

    async def record(self) -> type[NoResponse]:
        self.events.append("record")
        return NoResponse


async def test_method_that_ignores_its_cancellation_ends_with_the_connection() -> None:
    methods, socket = Methods(), LeavingPeer("ignore_cancellation", "record")
    serving = asyncio.create_task(RpcChannel(methods, socket).serve())
    await methods.started.wait()
    socket.left.set()
    done, _ = await asyncio.wait([serving], timeout=1)
    serving.cancel()
    assert done
    assert methods.events == []
