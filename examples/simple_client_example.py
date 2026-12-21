import asyncio

from fastapi_websocket_rpc import WebSocketRpcClient


async def run_client(uri: str) -> None:
    async with WebSocketRpcClient(uri) as client:
        response = await client.other.concat(a="hello", b=" world")
        print(response.result)


if __name__ == "__main__":
    asyncio.run(run_client("ws://127.0.0.1:9000/ws"))
