from __future__ import annotations

from contextlib import suppress
from typing import TYPE_CHECKING, Any

from fastapi import APIRouter, FastAPI, WebSocket, WebSocketDisconnect
from starlette.websockets import WebSocketState
from typing_extensions import override

from fastapi_websocket_rpc.connection_manager import ConnectionManager
from fastapi_websocket_rpc.logger import describe_error, get_logger
from fastapi_websocket_rpc.rpc_channel import (
    INTERNAL_ERROR,
    OnConnectCallback,
    OnDisconnectCallback,
    OnErrorCallback,
    RpcChannel,
    RpcChannelClosedException,
)
from fastapi_websocket_rpc.rpc_methods import RpcMethodsBase
from fastapi_websocket_rpc.schemas import WebSocketFrameType
from fastapi_websocket_rpc.simplewebsocket import JsonSerializingWebSocket, SimpleWebSocket

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable

    from fastapi_websocket_rpc.schemas import RpcMessage
    from fastapi_websocket_rpc.simplewebsocket import Frame, Transport

MESSAGE_TOO_BIG = 1009
# Starlette and the ASGI servers raise a RuntimeError for a message after a close.
SOCKET_CLOSED_ERRORS = (WebSocketDisconnect, RuntimeError)


class WebSocketSimplifier(SimpleWebSocket["Frame", "Frame"]):
    """Adapt an accepted FastAPI WebSocket to the transport interface."""

    def __init__(
        self, websocket: WebSocket, frame_type: WebSocketFrameType = WebSocketFrameType.Text
    ) -> None:
        self.websocket = websocket
        self.frame_type = frame_type
        self._close_code: int | None = None
        self._close_reason: str | None = None

    @property
    @override
    def close_code(self) -> int | None:
        """Status code of the close frame, from either side."""
        return self._close_code

    @property
    @override
    def close_reason(self) -> str | None:
        """Reason of the close frame, from either side."""
        return self._close_reason

    @override
    async def connect(self, uri: str, **connect_kwargs: Any) -> None:
        """A server-side transport is already connected when accepted."""

    @override
    async def send(self, msg: Frame) -> None:
        """Send bytes in a binary frame and str in a text frame."""
        try:
            # As in released versions: clients such as browsers rely on the kind of frame.
            if isinstance(msg, bytes):
                await self.websocket.send_bytes(msg)
            else:
                await self.websocket.send_text(msg)
        except SOCKET_CLOSED_ERRORS as error:
            raise RpcChannelClosedException("The WebSocket connection is closed.") from error

    @override
    async def recv(self) -> Frame | None:
        """Read a frame until the client disconnects."""
        try:
            if self.frame_type == WebSocketFrameType.Binary:
                frame = await self.websocket.receive_bytes()
            else:
                frame = await self.websocket.receive_text()
        except KeyError:
            frame = None
        except WebSocketDisconnect as disconnect:
            if self._close_code is None:
                self._close_code, self._close_reason = disconnect.code, disconnect.reason
            if (
                disconnect.code == MESSAGE_TOO_BIG
                and self.websocket.application_state == WebSocketState.CONNECTED
            ):
                get_logger("RPC_ENDPOINT").warning(
                    f"RPC connection closed: a message was too big ({MESSAGE_TOO_BIG})"
                )
            return None
        except RuntimeError:
            # The application closed the socket itself.
            return None
        if frame is None:
            raise ValueError(f"The peer sent a frame that is not {self.frame_type.value}.")
        return frame

    @override
    async def close(self, code: int = 1000, reason: str = "") -> None:
        """Send a close frame to the peer, unless the connection is closed already."""
        if WebSocketState.DISCONNECTED in (
            self.websocket.application_state,
            self.websocket.client_state,
        ):
            return
        # The ASGI server may have closed the connection before Starlette knows.
        with suppress(*SOCKET_CLOSED_ERRORS):
            await self.websocket.close(code, reason)
            self._close_code, self._close_reason = code, reason


class WebsocketRPCEndpoint:
    """Serve RPC methods over FastAPI WebSocket routes.

    Callbacks are async and take the channel of the connection.

    Args:
        methods: Methods the clients may call. Each connection gets a copy of the object.
        manager: Tracks the open connections, a new ConnectionManager by default.
        on_disconnect: Callbacks that run once when a connection ended.
        on_connect: Callbacks for a new connection. One that fails ends it.
        frame_type: WebSocket frames to accept. The serializing socket decides which ones are
            sent: binary frames if it returns bytes, else text frames.
        serializing_socket_cls: Encodes and decodes the messages on top of the transport.
        rpc_channel_get_remote_id: Ask each client for its channel ID, for
            RpcChannel.get_other_channel_id.
        on_error: Callbacks for the error of a failed message, which they also take.
        default_response_timeout: Seconds a call to a client waits for its reply, None for
            no limit.
    """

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
        default_response_timeout: float | None = None,
    ) -> None:
        self.manager: ConnectionManager = manager if manager is not None else ConnectionManager()
        self.methods: RpcMethodsBase = methods if methods is not None else RpcMethodsBase()
        self._on_disconnect = list(on_disconnect or [])
        self._on_connect = list(on_connect or [])
        self._on_error = list(on_error or [])
        self._frame_type = frame_type
        self._serializing_socket_cls = serializing_socket_cls
        self._rpc_channel_get_remote_id = rpc_channel_get_remote_id
        self._default_response_timeout = default_response_timeout

    def register_connect_handler(self, callbacks: Iterable[OnConnectCallback]) -> None:
        """Add callbacks that run with the channel of every new connection.

        One that raises ends the connection. RpcRefusedError also tells the peer why.
        """
        self._on_connect.extend(callbacks)

    def register_disconnect_handler(self, callbacks: Iterable[OnDisconnectCallback]) -> None:
        """Add callbacks that run once with the channel of every connection that ended."""
        self._on_disconnect.extend(callbacks)

    def register_error_handler(self, callbacks: Iterable[OnErrorCallback]) -> None:
        """Add callbacks that run with the channel and the error of a failed message.

        One that raises RpcRefusedError chooses what the peer is told.
        """
        self._on_error.extend(callbacks)

    async def main_loop(
        self, websocket: WebSocket, client_id: str | None = None, **kwargs: Any
    ) -> None:
        """Accept one connection and serve calls until disconnection.

        Cancelling it runs the disconnect callbacks and sends no close frame. Call
        ``websocket.close(code, reason)`` afterwards, or the peer sees a lost connection.

        Args:
            websocket: FastAPI WebSocket to accept.
            client_id: Optional client identifier for the context of the channel.
            **kwargs: channel_id and default_response_timeout are options of RpcChannel.
                Any other name is a value for its context, except the reserved methods,
                socket and sync_channel_id.

        Raises:
            TypeError: A context value has a reserved name. The connection is not accepted.
        """
        for name in ("methods", "socket", "sync_channel_id"):
            if name in kwargs:
                raise TypeError(
                    f"main_loop cannot use {name} as a context name. RpcChannel reserves it."
                )
        try:
            await self.manager.connect(websocket)
        except WebSocketDisconnect:
            get_logger("RPC_ENDPOINT").debug("The peer left during the WebSocket handshake")
            return
        transport = WebSocketSimplifier(websocket, frame_type=self._frame_type)
        channel = None
        try:
            if client_id is not None:
                kwargs["client_id"] = client_id
            kwargs.setdefault("default_response_timeout", self._default_response_timeout)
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
            # The channel logs its own failures and closes the connection.
            if channel is None:
                get_logger("RPC_ENDPOINT").warning(f"RPC connection failed {describe_error(error)}")
                await transport.close(INTERNAL_ERROR, "internal error")
        finally:
            if channel is None:
                self.manager.disconnect(websocket)
            else:
                await self.handle_disconnect(websocket, channel)

    async def handle_disconnect(self, websocket: WebSocket, channel: RpcChannel) -> None:
        """Unregister the connection before notifying disconnect observers."""
        try:
            self.manager.disconnect(websocket)
        finally:
            await channel.on_disconnect()

    def register_route(self, router: FastAPI | APIRouter, path: str = "/ws") -> None:
        """Add a WebSocket route to an application or router."""

        @router.websocket(path)
        async def websocket_endpoint(websocket: WebSocket) -> None:
            await self.main_loop(websocket)
