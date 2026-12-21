import asyncio
import os

from fastapi_websocket_rpc import WebSocketRpcClient


async def run_client(uri: str) -> None:
    headers = {"X-Token": os.environ["RPC_TOKEN"]}
    async with WebSocketRpcClient(uri, additional_headers=headers) as client:
        response = await client.other.echo(text="Hello World!")
        print(response.result)


if __name__ == "__main__":
    asyncio.run(run_client("ws://127.0.0.1:8000/ws/a3"))
