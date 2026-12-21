from __future__ import annotations

from typing import TYPE_CHECKING

from fastapi import FastAPI

from fastapi_websocket_rpc import RpcMethodsBase, WebSocketRpcClient, WebsocketRPCEndpoint

if TYPE_CHECKING:
    from collections.abc import Sequence

    from tests.conftest import Server


class RpcCalculator(RpcMethodsBase):
    async def add(self, a: float, b: float) -> float:
        return a + b

    async def count(self, values: Sequence[int]) -> int:
        return len(values)

    async def multiply(self, a: float, b: float) -> float:
        return a * b


async def test_custom_server_methods(run_server: Server) -> None:
    app = FastAPI()
    WebsocketRPCEndpoint(RpcCalculator()).register_route(app)
    async with run_server(app) as uri, WebSocketRpcClient(uri, retry_config=False) as client:
        assert (await client.other.add(a=1.5, b=2)).result == 3.5
        assert (await client.other.multiply(a=1.5, b=2)).result == 3
        assert (await client.other.count(values=[1, 2])).result == 2
