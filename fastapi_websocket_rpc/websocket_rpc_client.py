from __future__ import annotations

import asyncio
from contextlib import suppress
from socket import SHUT_RDWR
from threading import Event
from typing import TYPE_CHECKING, Any, ClassVar, Literal, Self

from tenacity import AsyncRetrying, retry_if_exception, wait_random_exponential
from typing_extensions import override
from websockets.asyncio.client import ClientConnection, connect
from websockets.exceptions import ConnectionClosed
from websockets.frames import Close, CloseCode

from fastapi_websocket_rpc.logger import get_logger
from fastapi_websocket_rpc.rpc_channel import (
    DEFAULT_TIMEOUT,
    MAX_CLOSE_REASON_BYTES,
    OnConnectCallback,
    OnDisconnectCallback,
    OnErrorCallback,
    RpcCaller,
    RpcChannel,
    Timeout,
)
from fastapi_websocket_rpc.rpc_methods import PING_RESPONSE, RpcMethodsBase
from fastapi_websocket_rpc.simplewebsocket import JsonSerializingWebSocket, SimpleWebSocket

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable

    import websocket

    from fastapi_websocket_rpc.schemas import RpcMessage, RpcResponse
    from fastapi_websocket_rpc.simplewebsocket import Frame, Transport

CLOSE_TIMEOUT = 3
NORMAL_CLOSE_CODES = {CloseCode.NORMAL_CLOSURE, CloseCode.GOING_AWAY, CloseCode.NO_STATUS_RCVD}


def _status_code(error: BaseException) -> int | None:
    status = getattr(getattr(error, "response", error), "status_code", None)
    return status if isinstance(status, int) else None


def _warn_connection_failure(error: Exception) -> None:
    # Exception text may contain the URL, credentials or handshake response body.
    reason = type(error).__name__
    if (status := _status_code(error)) is not None:
        reason += f", HTTP {status}"
    elif isinstance(error, OSError) and error.errno is not None:
        reason += f", errno {error.errno}"
    get_logger("RPC_CLIENT").warning(f"RPC connection failed ({reason})")


def _warn_connection_closed(close: Close) -> None:
    if close.code in NORMAL_CLOSE_CODES:
        return
    if close.code == CloseCode.ABNORMAL_CLOSURE:
        summary = "RPC connection lost (1006)"
    else:
        # The peer chooses the reason: keep it on one short line.
        reason = "".join(char for char in close.reason if char.isprintable())
        summary = f"RPC connection closed ({int(close.code)}): {reason[:MAX_CLOSE_REASON_BYTES]}"
    get_logger("RPC_CLIENT").warning(summary)


def _first_close(closed: ConnectionClosed) -> Close:
    """Return the close frame that ended the connection, from either side."""
    if closed.sent is not None and closed.rcvd_then_sent is not True:
        return closed.sent
    return closed.rcvd or Close(CloseCode.ABNORMAL_CLOSURE, "")


class ProxyEnabledWebSocketClientHandler(SimpleWebSocket["Frame", "Frame"]):
    """Run the optional synchronous websocket-client transport off the event loop."""

    def __init__(self) -> None:
        try:
            import websocket  # noqa: PLC0415 - loaded only for this optional transport.
        except ImportError as error:
            raise RuntimeError(
                "Install fastapi-websocket-rpc[websocket-client] for this handler."
            ) from error
        self._client = websocket
        self._websocket: websocket.WebSocket | None = None
        self._close: Close | None = None
        self._closing = False
        self._ended = Event()
        self._idle = Event()
        self._idle.set()

    @property
    def _connection(self) -> websocket.WebSocket:
        if self._websocket is None:
            raise RuntimeError("Call connect() before using this WebSocket.")
        return self._websocket

    @property
    @override
    def close_code(self) -> int | None:
        """Status code of the first close frame, 1006 if the connection was lost."""
        return None if self._close is None else self._close.code

    @property
    @override
    def close_reason(self) -> str | None:
        """Reason of the first close frame."""
        return None if self._close is None else self._close.reason

    @override
    async def connect(self, uri: str, **connect_kwargs: Any) -> None:
        """Open a connection with websocket-client options."""
        try:
            self._websocket = await asyncio.to_thread(
                self._client.create_connection, uri, **connect_kwargs
            )
        except Exception as error:
            _warn_connection_failure(error)
            raise

    @override
    async def send(self, msg: Frame) -> None:
        """Send one text or binary frame."""
        if isinstance(msg, bytes):
            await asyncio.to_thread(self._connection.send_binary, msg)
        else:
            await asyncio.to_thread(self._connection.send, msg)

    @override
    async def recv(self) -> Frame | None:
        """Read one frame or return None once the connection is closed."""
        connection = self._connection
        if self._ended.is_set():
            return None
        frame = await asyncio.to_thread(self._read, connection)
        if frame is None and self._close is not None and not self._closing:
            _warn_connection_closed(self._close)
        return frame

    def _read(self, connection: websocket.WebSocket) -> Frame | None:
        """Block until the next frame. Release the socket when there is none."""
        self._idle.clear()
        try:
            with connection.readlock:
                opcode, received = connection.recv_data()
            data = bytes(received)
            if opcode == self._client.ABNF.OPCODE_TEXT:
                return data.decode()
            if opcode == self._client.ABNF.OPCODE_BINARY:
                return data
            self._end(connection, Close.parse(data))
        except self._client.WebSocketTimeoutException:
            raise
        except (self._client.WebSocketPayloadException, UnicodeDecodeError):
            self._fail(connection, Close(CloseCode.INVALID_DATA, "invalid UTF-8"))
        except self._client.WebSocketProtocolException:
            self._fail(connection, Close(CloseCode.PROTOCOL_ERROR, "protocol error"))
        except (self._client.WebSocketException, OSError):
            self._end(connection, Close(CloseCode.ABNORMAL_CLOSURE, ""))
        finally:
            self._idle.set()
        return None

    def _fail(self, connection: websocket.WebSocket, close: Close) -> None:
        with suppress(self._client.WebSocketException, OSError):
            connection.send_close(close.code, close.reason)
        self._end(connection, close)

    def _end(self, connection: websocket.WebSocket, close: Close) -> None:
        if self._close is None:
            self._close = close
        connection.shutdown()
        self._ended.set()

    @override
    async def close(self, code: int = 1000, reason: str = "") -> None:
        """Close the connection. A peer that does not answer is dropped after 3 seconds."""
        connection = self._websocket
        if connection is None or self._close is not None:
            return
        self._closing = True
        self._close = Close(code, reason)
        try:
            with suppress(TimeoutError):
                async with asyncio.timeout(CLOSE_TIMEOUT):
                    await asyncio.to_thread(self._finish, connection, self._close)
        finally:
            # Closing the descriptor does not wake a thread that reads from it.
            if (sock := connection.sock) is not None:
                with suppress(OSError):
                    sock.shutdown(SHUT_RDWR)
            if self._idle.is_set():
                connection.shutdown()

    def _finish(self, connection: websocket.WebSocket, close: Close) -> None:
        """Send the close frame, then read until the peer answers it."""
        with suppress(self._client.WebSocketException, OSError):
            connection.send_close(close.code, close.reason)
        with suppress(self._client.WebSocketTimeoutException):
            while not self._ended.is_set():
                self._idle.wait()
                self._read(connection)


class WebSocketsClientHandler(SimpleWebSocket["Frame", "Frame"]):
    """Default asyncio transport based on websockets."""

    def __init__(self) -> None:
        self._websocket: ClientConnection | None = None
        self._close_known = False

    @property
    def _connection(self) -> ClientConnection:
        if self._websocket is None:
            raise RuntimeError("Call connect() before using this WebSocket.")
        return self._websocket

    @property
    def _closed(self) -> ConnectionClosed | None:
        if self._websocket is None or self._websocket.close_code is None:
            return None
        return self._websocket.protocol.close_exc

    @property
    @override
    def close_code(self) -> int | None:
        """Status code of the first close frame, 1006 if the connection was lost."""
        return None if (closed := self._closed) is None else _first_close(closed).code

    @property
    @override
    def close_reason(self) -> str | None:
        """Reason of the first close frame."""
        return None if (closed := self._closed) is None else _first_close(closed).reason

    @override
    async def connect(self, uri: str, **connect_kwargs: Any) -> None:
        """Open an asyncio WebSocket connection."""
        try:
            self._websocket = await connect(uri, **connect_kwargs)
        except Exception as error:
            _warn_connection_failure(error)
            raise

    @override
    async def send(self, msg: Frame) -> None:
        """Send one text or binary frame."""
        await self._connection.send(msg)

    @override
    async def recv(self) -> Frame | None:
        """Read one frame or return None once the connection is closed."""
        connection = self._connection
        try:
            return await connection.recv()
        except ConnectionClosed as closed:
            if not self._close_known:
                self._close_known = True
                close = _first_close(closed)
                if close is closed.sent and close.code == CloseCode.MESSAGE_TOO_BIG:
                    protocol = connection.protocol
                    limit = protocol.max_message_size or protocol.max_fragment_size
                    close = Close(close.code, f"a message is over max_size, {limit} bytes")
                _warn_connection_closed(close)
            return None

    @override
    async def close(self, code: int = 1000, reason: str = "") -> None:
        """Close the connection if it was opened."""
        if self._websocket is not None:
            self._close_known = True
            await self._websocket.close(code, reason)


def isNotForbbiden(value: BaseException) -> bool:
    """Retry connection failures except HTTP 401 and 403 responses."""
    return _status_code(value) not in {401, 403}


class WebSocketRpcClient:
    """Connect to an RPC endpoint and optionally expose local methods to the peer."""

    DEFAULT_RETRY_CONFIG: ClassVar[dict[str, Any]] = {
        "wait": wait_random_exponential(min=0.1, max=120),
        "retry": retry_if_exception(isNotForbbiden),
        "reraise": True,
    }
    WAIT_FOR_INITIAL_CONNECTION = 1
    MAX_CONNECTION_ATTEMPTS = 5

    def __init__(
        self,
        uri: str,
        methods: RpcMethodsBase | None = None,
        retry_config: dict[str, Any] | Literal[False] | None = None,
        default_response_timeout: float | None = None,
        on_connect: Iterable[OnConnectCallback] | None = None,
        *,
        on_disconnect: Iterable[OnDisconnectCallback] | None = None,
        on_error: Iterable[OnErrorCallback] | None = None,
        keep_alive: float = 0,
        serializing_socket_cls: Callable[
            [Transport], SimpleWebSocket[RpcMessage, object]
        ] = JsonSerializingWebSocket,
        websocket_client_handler_cls: Callable[[], Transport] = WebSocketsClientHandler,
        **kwargs: Any,
    ) -> None:
        self.methods = methods or RpcMethodsBase()
        self.connect_kwargs = kwargs
        self.uri = uri
        self._read_task: asyncio.Task[None] | None = None
        self._keep_alive_task: asyncio.Task[None] | None = None
        self._keep_alive_interval = keep_alive
        self.default_response_timeout = default_response_timeout
        self.retry_config = retry_config if retry_config is not None else self.DEFAULT_RETRY_CONFIG
        self._on_disconnect = on_disconnect
        self._on_connect = on_connect
        self._on_error = on_error
        self._serializing_socket_cls = serializing_socket_cls
        self._websocket_client_handler_cls = websocket_client_handler_cls
        self.ws: SimpleWebSocket[RpcMessage, object] | None = None
        self._channel: RpcChannel | None = None

    @property
    def channel(self) -> RpcChannel:
        """Return the active channel after entering this client's context."""
        if self._channel is None:
            raise RuntimeError("Use the RPC client in an async with block before making calls.")
        return self._channel

    async def __connect__(self) -> Self:
        self.ws = self._serializing_socket_cls(self._websocket_client_handler_cls())
        await self.ws.connect(self.uri, **self.connect_kwargs)
        try:
            self._channel = RpcChannel(
                self.methods, self.ws, default_response_timeout=self.default_response_timeout
            )
            self.channel.register_connect_handler(self._on_connect)
            self.channel.register_disconnect_handler(self._on_disconnect)
            self.channel.register_error_handler(self._on_error)
            self._read_task = asyncio.create_task(self.reader())
            await self.wait_on_rpc_ready()
            self._start_keep_alive_task()
            await self.channel.on_connect()
        except BaseException:
            await self.close()
            raise
        return self

    async def __aenter__(self) -> Self:
        if self.retry_config is False:
            return await self.__connect__()
        return await AsyncRetrying(**self.retry_config)(self.__connect__)

    async def __aexit__(self, *args: object) -> None:
        await self.close()

    async def close(self) -> None:
        """Close the transport and stop background work on all exit paths."""
        try:
            if self._channel is not None:
                await self._channel.close()
            elif self.ws is not None:
                await self.ws.close()
        finally:
            tasks = [
                task
                for task in (self._read_task, self._keep_alive_task)
                if task is not None and task is not asyncio.current_task()
            ]
            self.cancel_tasks()
            await asyncio.gather(*tasks, return_exceptions=True)

    def cancel_tasks(self) -> None:
        """Stop keep-alive and reader tasks."""
        self._cancel_keep_alive_task()
        self.cancel_reader_task()

    def cancel_reader_task(self) -> None:
        """Cancel the active reader, if any."""
        if self._read_task is not None and self._read_task is not asyncio.current_task():
            self._read_task.cancel()
            self._read_task = None

    async def reader(self) -> None:
        """Read and dispatch RPC calls until the peer disconnects."""
        try:
            await self.channel.serve()
        finally:
            self._cancel_keep_alive_task()
            await self.channel.close()

    async def _keep_alive(self) -> None:
        while True:
            await asyncio.sleep(self._keep_alive_interval)
            await self.ping()

    async def wait_on_rpc_ready(self) -> None:
        """Reject a connected socket that never acknowledges an RPC ping."""
        for _ in range(self.MAX_CONNECTION_ATTEMPTS):
            try:
                await asyncio.wait_for(self.ping(), self.WAIT_FOR_INITIAL_CONNECTION)
            except TimeoutError:
                continue
            else:
                return
        raise TimeoutError("The server did not acknowledge the initial RPC ping.")

    async def ping(self) -> RpcResponse[Any]:
        """Send an RPC health check and verify the reply."""
        answer = await self.channel.call("_ping_")
        if answer.result != PING_RESPONSE:
            raise ValueError("The peer returned an invalid RPC ping response.")
        return answer

    def _cancel_keep_alive_task(self) -> None:
        if self._keep_alive_task is not None:
            self._keep_alive_task.cancel()
            self._keep_alive_task = None

    def _start_keep_alive_task(self) -> None:
        if self._keep_alive_interval > 0:
            self._keep_alive_task = asyncio.create_task(self._keep_alive())

    async def wait_on_reader(self) -> None:
        """Join the internal reader and propagate its errors."""
        if self._read_task is not None:
            await self._read_task

    async def call(
        self, name: str, args: dict[str, object] | None = None, timeout: Timeout = DEFAULT_TIMEOUT
    ) -> RpcResponse[Any]:
        """Call a method and wait for its response using the configured timeout."""
        return await self.channel.call(name, args, timeout=timeout)

    @property
    def other(self) -> RpcCaller:
        """Expose remote methods as awaitable calls."""
        return self.channel.other
