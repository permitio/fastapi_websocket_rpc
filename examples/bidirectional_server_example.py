import uvicorn
from fastapi import FastAPI

from fastapi_websocket_rpc import RpcChannel, RpcMethodsBase, WebsocketRPCEndpoint


class ConcatServer(RpcMethodsBase):
    async def concat(self, a: str = "", b: str = "") -> str:
        await self.channel.other.allow_exit()
        return a + b


async def on_connect(channel: RpcChannel) -> None:
    await channel.other.allow_queries()


app = FastAPI()
WebsocketRPCEndpoint(ConcatServer(), on_connect=[on_connect]).register_route(app)

if __name__ == "__main__":
    uvicorn.run(app, host="127.0.0.1", port=9000)
