import asyncio

from fastapi_websocket_rpc import RpcMethodsBase, WebSocketRpcClient


class WaitingClient(RpcMethodsBase):
    def __init__(self) -> None:
        self.can_send_queries = asyncio.Event()
        self.can_exit = asyncio.Event()

    async def allow_queries(self) -> None:
        self.can_send_queries.set()

    async def allow_exit(self) -> None:
        self.can_exit.set()


async def run_client(uri: str) -> None:
    methods = WaitingClient()
    async with WebSocketRpcClient(uri, methods) as client:
        await methods.can_send_queries.wait()
        response = await client.other.concat(a="hello", b=" world")
        print(response.result)
        await methods.can_exit.wait()


if __name__ == "__main__":
    asyncio.run(run_client("ws://127.0.0.1:9000/ws"))
