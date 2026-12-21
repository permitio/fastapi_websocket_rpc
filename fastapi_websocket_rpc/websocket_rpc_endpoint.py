from __future__ import annotations

from typing import TYPE_CHECKING, Any

from fastapi import APIRouter, FastAPI, WebSocket, WebSocketDisconnect
from typing_extensions import override

from fastapi_websocket_rpc.connection_manager import ConnectionManager
from fastapi_websocket_rpc.logger import get_logger
from fastapi_websocket_rpc.rpc_channel import (
    OnConnectCallback,
    OnDisconnectCallback,
    OnErrorCallback,
    RpcChannel,
)
from fastapi_websocket_rpc.rpc_methods import RpcMethodsBase
from fastapi_websocket_rpc.schemas import WebSocketFrameType
from fastapi_websocket_rpc.simplewebsocket import JsonSerializingWebSocket, SimpleWebSocket

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable

    from fastapi_websocket_rpc.schemas import RpcMessage
    from fastapi_websocket_rpc.simplewebsocket import Frame, Transport


class WebSocketSimplifier(SimpleWebSocket["Frame", "Frame"]):
    """Adapt an accepted FastAPI WebSocket to the transport interface."""

    def __init__(
        self, websocket: WebSocket, frame_type: WebSocketFrameType = WebSocketFrameType.Text
    ) -> None:
        self.websocket = websocket
        self.frame_type = frame_type

    @override
    async def connect(self, uri: str, **connect_kwargs: Any) -> None:
        """A server-side transport is already connected when accepted."""

    @override
    async def send(self, msg: Frame) -> None:
        """Send one frame in the configured format."""
        if self.frame_type == WebSocketFrameType.Binary:
            await self.websocket.send_bytes(msg if isinstance(msg, bytes) else msg.encode())
        else:
            await self.websocket.send_text(msg if isinstance(msg, str) else msg.decode())

    @override
    async def recv(self) -> Frame | None:
        """Read a frame until the client disconnects."""
        try:
            if self.frame_type == WebSocketFrameType.Binary:
                return await self.websocket.receive_bytes()
            return await self.websocket.receive_text()
        except WebSocketDisconnect:
            return None

    @override
    async def close(self, code: int = 1000) -> None:
        """Send a close frame to the peer."""
        await self.websocket.close(code)


class WebsocketRPCEndpoint:
    """Serve RPC methods over FastAPI WebSocket routes."""

    def __init__(
        self,
        methods: RpcMethodsBase | None = None,
        manager: ConnectionManager | None = None,
        on_disconnect: Iterable[OnDisconnectCallback] | None = None,
        on_connect: Iterable[OnConnectCallback] | None = None,
        frame_type: WebSocketFrameType = WebSocketFrameType.Text,
        *,
        serializing_socket_cls: Callable[
            [Transport], SimpleWebSocket[RpcMessage, object]
        ] = JsonSerializingWebSocket,
        rpc_channel_get_remote_id: bool = False,
        on_error: Iterable[OnErrorCallback] | None = None,
    ) -> None:
        self.manager = manager if manager is not None else ConnectionManager()
        self.methods = methods if methods is not None else RpcMethodsBase()
        self._on_disconnect = on_disconnect
        self._on_connect = on_connect
        self._on_error = on_error
        self._frame_type = frame_type
        self._serializing_socket_cls = serializing_socket_cls
        self._rpc_channel_get_remote_id = rpc_channel_get_remote_id

    async def main_loop(
        self, websocket: WebSocket, client_id: str | None = None, **kwargs: Any
    ) -> None:
        """Accept one connection and serve calls until disconnection.

        Args:
            websocket: FastAPI WebSocket to accept.
            client_id: Optional client identifier supplied by the route.
            **kwargs: Connection options and context values for RpcChannel.
        """
        await self.manager.connect(websocket)
        channel = None
        try:
            transport = WebSocketSimplifier(websocket, frame_type=self._frame_type)
            if client_id is not None:
                kwargs["client_id"] = client_id
            channel = RpcChannel(
                self.methods,
                self._serializing_socket_cls(transport),
                sync_channel_id=self._rpc_channel_get_remote_id,
                **kwargs,
            )
            channel.register_connect_handler(self._on_connect)
            channel.register_disconnect_handler(self._on_disconnect)
            channel.register_error_handler(self._on_error)
            await channel.serve(connect=True)
        except Exception as error:  # noqa: BLE001 - isolate failures to this connection.
            reason = error.exceptions[0] if isinstance(error, ExceptionGroup) else error
            get_logger("RPC_ENDPOINT").warning(f"RPC connection failed ({type(reason).__name__})")
            await websocket.close(code=1011)
        finally:
            if channel is None:
                self.manager.disconnect(websocket)
            else:
                await self.handle_disconnect(websocket, channel)

    async def handle_disconnect(self, websocket: WebSocket, channel: RpcChannel) -> None:
        """Unregister the connection before notifying disconnect observers."""
        self.manager.disconnect(websocket)
        await channel.on_disconnect()

    def register_route(self, router: FastAPI | APIRouter, path: str = "/ws") -> None:
        """Add a WebSocket route to an application or router."""

        @router.websocket(path)
        async def websocket_endpoint(websocket: WebSocket) -> None:
            await self.main_loop(websocket)
