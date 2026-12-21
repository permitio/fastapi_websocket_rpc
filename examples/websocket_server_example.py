import os
import secrets
from typing import Annotated

import uvicorn
from fastapi import Depends, FastAPI, Header, WebSocket, WebSocketException

from fastapi_websocket_rpc import RpcMethodsBase, WebsocketRPCEndpoint


class EchoMethods(RpcMethodsBase):
    async def echo(self, text: str) -> str:
        return text


async def authenticate(x_token: Annotated[str, Header()]) -> None:
    expected = os.environ["RPC_TOKEN"]
    if not expected or not secrets.compare_digest(expected.encode(), x_token.encode()):
        raise WebSocketException(code=1008)


app = FastAPI()
endpoint = WebsocketRPCEndpoint(EchoMethods())


@app.websocket("/ws/{client_id}", dependencies=[Depends(authenticate)])
async def websocket_rpc_endpoint(websocket: WebSocket, client_id: str) -> None:
    await endpoint.main_loop(websocket, client_id)


if __name__ == "__main__":
    uvicorn.run(app, host="127.0.0.1", port=8000)
