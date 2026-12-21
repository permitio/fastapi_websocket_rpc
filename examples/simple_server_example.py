import uvicorn
from fastapi import FastAPI

from fastapi_websocket_rpc import RpcMethodsBase, WebsocketRPCEndpoint


class ConcatServer(RpcMethodsBase):
    async def concat(self, a: str = "", b: str = "") -> str:
        return a + b


app = FastAPI()
WebsocketRPCEndpoint(ConcatServer()).register_route(app)

if __name__ == "__main__":
    uvicorn.run(app, host="127.0.0.1", port=9000)
