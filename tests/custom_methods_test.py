from __future__ import annotations

from typing import TYPE_CHECKING

from fastapi import FastAPI

from fastapi_websocket_rpc import (
    RpcChannel,
    RpcMethodsBase,
    WebSocketRpcClient,
    WebsocketRPCEndpoint,
)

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


class Inbox(RpcMethodsBase):
    def __init__(self) -> None:
        self.messages: list[str] = []

    def __len__(self) -> int:
        return len(self.messages)

    async def deliver(self, text: str) -> None:
        self.messages.append(text)


async def test_client_exposes_a_methods_object_that_is_empty(run_server: Server) -> None:
    async def greet(channel: RpcChannel) -> None:
        await channel.other.deliver(text="hello")

    app = FastAPI()
    WebsocketRPCEndpoint(on_connect=[greet]).register_route(app)
    inbox = Inbox()
    async with run_server(app) as uri, WebSocketRpcClient(uri, inbox, retry_config=False) as client:
        await client.ping()
        assert inbox.messages == ["hello"]
