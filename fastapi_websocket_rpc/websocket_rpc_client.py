from __future__ import annotations

import asyncio
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
from contextvars import ContextVar
from functools import partial
from inspect import isawaitable
from socket import SHUT_RDWR, SHUT_WR
from threading import Event, Lock, Timer
from typing import TYPE_CHECKING, Any, ClassVar, Literal, Self
from urllib.parse import urlsplit

from tenacity import (
    AsyncRetrying,
    retry_if_exception,
    retry_if_exception_type,
    wait_random_exponential,
)
from typing_extensions import override
from websockets.asyncio.client import ClientConnection, connect
from websockets.exceptions import ConnectionClosed, InvalidURI, PayloadTooBig
from websockets.frames import Close, CloseCode

from fastapi_websocket_rpc.logger import get_logger
from fastapi_websocket_rpc.rpc_channel import (
    DEFAULT_TIMEOUT,
    INTERNAL_ERROR,
    MAX_CLOSE_REASON_BYTES,
    OnConnectCallback,
    OnDisconnectCallback,
    OnErrorCallback,
    RpcCaller,
    RpcChannel,
    RpcChannelClosedException,
    Timeout,
    _disconnecting,
    _is_cancelled,
)
from fastapi_websocket_rpc.rpc_methods import PING_RESPONSE, RpcMethodsBase
from fastapi_websocket_rpc.schemas import WebSocketFrameType
from fastapi_websocket_rpc.simplewebsocket import JsonSerializingWebSocket, SimpleWebSocket

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Iterable, Mapping
    from typing import ParamSpec, TypeVar

    import websocket
    from tenacity import RetryCallState

    from fastapi_websocket_rpc.schemas import RpcMessage, RpcResponse
    from fastapi_websocket_rpc.simplewebsocket import Frame, Transport

    P = ParamSpec("P")
    T = TypeVar("T")

# As in websockets.
OPEN_TIMEOUT = 10
MAX_MESSAGE_BYTES = 2**20
PING_TIMEOUT = 20
CLOSE_TIMEOUT = 3
SEND_CLOSE_TIMEOUT = 0.2
NORMAL_CLOSE_CODES = {CloseCode.NORMAL_CLOSURE, CloseCode.GOING_AWAY, CloseCode.NO_STATUS_RCVD}
# For a keep-alive ping of a client without a response timeout.
KEEP_ALIVE_TIMEOUT = 60

# The reader task that runs the current method or callback.
_reading: ContextVar[asyncio.Task[Any] | None] = ContextVar("_reading", default=None)


def _runs_for_a_connection() -> bool:
    """Return whether a method or a callback of any connection runs the current code."""
    return any(
        task is not None and not task.done() for task in (_reading.get(), _disconnecting.get())
    )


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
        summary = f"RPC connection closed ({int(close.code)})"
        if reason:
            summary += f": {reason[:MAX_CLOSE_REASON_BYTES]}"
    get_logger("RPC_CLIENT").warning(summary)


def _refused_message(close: Close) -> Close:
    # A server uses the same words for a message over its own limit.
    return Close(close.code, f"this client refused a message: {close.reason}")


def _first_close(closed: ConnectionClosed) -> Close:
    """Return the close frame that ended the connection, from either side."""
    if closed.sent is not None and closed.rcvd_then_sent is not True:
        return closed.sent
    return closed.rcvd or Close(CloseCode.ABNORMAL_CLOSURE, "")


def _check_uri(uri: str) -> None:
    try:
        parts = urlsplit(uri)
        valid = parts.scheme in {"ws", "wss"} and bool(parts.hostname) and parts.port != 0
    except ValueError as error:
        raise InvalidURI(uri, "the host or the port is invalid") from error
    if not valid:
        raise InvalidURI(uri, "it needs the scheme ws or wss, and a host")


def _check_pong(answer: RpcResponse[Any]) -> RpcResponse[Any]:
    if answer.result != PING_RESPONSE:
        raise ValueError("The peer returned an invalid RPC ping response.")
    return answer


def _mark_as_reported(task: asyncio.Task[Any]) -> None:
    """Keep asyncio from logging an error that others have logged."""
    if not task.cancelled():
        task.exception()


def _wake_threads(connection: websocket.WebSocket) -> None:
    """End the reads and sends of other threads, which closing the descriptor does not."""
    if (sock := connection.sock) is not None:
        # macOS refuses to shut down both directions once the peer has ended one.
        for direction in (SHUT_RDWR, SHUT_WR):
            with suppress(OSError):
                sock.shutdown(direction)


def _discard(connection: websocket.WebSocket) -> None:
    """Read until the peer closes, for 3 seconds at most.

    Closing a socket with unread data resets the connection, so the peer may lose the close
    frame.
    """
    deadline = time.monotonic() + CLOSE_TIMEOUT
    if (sock := connection.sock) is not None:
        with suppress(OSError):
            while (left := deadline - time.monotonic()) > 0:
                sock.settimeout(left)
                if not sock.recv(2**16):
                    return


def _check_next_frame(connection: websocket.WebSocket, max_size: int) -> None:
    """Read the header of the next frame and refuse it before its payload is in memory."""
    buffer = connection.frame_buffer
    if buffer.needs_header():
        buffer.recv_header()
    if buffer.needs_length():
        buffer.recv_length()
    # The fragments of a message add up.
    fragments = connection.cont_frame.cont_data
    received = 0 if fragments is None else len(fragments[1])
    size = buffer.length or 0
    if received + size > max_size:
        raise PayloadTooBig(size, max_size - received, received or None)


class _ControlFrame:
    """Stands for a ping or a pong, which only shows that the peer is there."""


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
        self._close_known = False
        self._received_close: Close | None = None
        self._answering: Timer | None = None
        self._failed = False
        self._ended = Event()
        self._idle = Event()
        self._idle.set()
        self._threads: ThreadPoolExecutor
        self._released = False
        self._frame_type = WebSocketFrameType.Text
        self._heard = asyncio.Event()
        self._reading_since: float | None = None
        self._pinging: asyncio.Task[None] | None = None

    def _in_thread(
        self, function: Callable[P, T], *args: P.args, **kwargs: P.kwargs
    ) -> asyncio.Future[T]:
        call = partial(function, *args, **kwargs)
        return asyncio.get_running_loop().run_in_executor(self._threads, call)

    def _release(self) -> None:
        """Let the threads end. Only the event loop starts calls, so none can come too late."""
        self._released = True
        if self._pinging is not None:
            self._pinging.cancel()
        self._threads.shutdown(wait=False)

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
        """Open a connection with websocket-client options.

        Args:
            uri: Address of the server.
            **connect_kwargs: Options of websocket.create_connection. ``timeout`` limits the
                opening handshake, by default to 10 seconds, not the connection afterwards.
                With ``ping_interval`` the peer gets a WebSocket ping every so many seconds,
                and the connection ends when nothing arrives for ``ping_timeout`` seconds after
                it, by default 20. There are no pings by default, because a server of 0.1.x may
                not read, so not answer, while a method runs.
                Redirects are followed only with ``redirect_limit``. Every target gets the
                same headers and cookies.
                ``max_size`` limits the bytes of a received message, by default to 1 MiB.
                None lifts the limit.
                ``frame_type`` is the kind of frame to send, also for a message that is bytes.
                Pass WebSocketFrameType.Binary for an endpoint with that frame type.

        Raises:
            TimeoutError: The server did not complete the handshake in time.
        """
        _check_uri(uri)
        # One thread reads, one sends, one pings and one closes. A read blocks its thread until
        # a message arrives, so a few connections would use up those the event loop shares.
        self._threads = ThreadPoolExecutor(4, thread_name_prefix="rpc-websocket")
        self._released = False
        limit = connect_kwargs.pop("timeout", OPEN_TIMEOUT)
        self._frame_type = connect_kwargs.pop("frame_type", WebSocketFrameType.Text)
        ping_interval = connect_kwargs.pop("ping_interval", None)
        ping_timeout = connect_kwargs.pop("ping_timeout", PING_TIMEOUT)
        connect_kwargs.setdefault("redirect_limit", 0)
        try:
            # The timeout of websocket-client starts again with every read.
            async with asyncio.timeout(limit):
                self._websocket = await self._open(uri, limit, connect_kwargs)
        except (TimeoutError, self._client.WebSocketTimeoutException) as error:
            raise TimeoutError("timed out during opening handshake") from error
        finally:
            if self._websocket is None:
                self._release()
        if ping_interval is not None:
            self._pinging = asyncio.create_task(
                self._ping_peer(self._websocket, ping_interval, ping_timeout)
            )

    async def _ping_peer(
        self, connection: websocket.WebSocket, interval: float, timeout: float | None
    ) -> None:
        """End the connection when the peer sends nothing after a ping."""
        sending: asyncio.Future[None] | None = None
        while True:
            await asyncio.sleep(interval)
            if self.close_code is not None:
                return
            self._heard.clear()
            asked = asyncio.get_running_loop().time()
            # A peer that froze during a send leaves no room for the ping either.
            if sending is None or sending.done():
                sending = self._in_thread(self._send_ping, connection)
            try:
                async with asyncio.timeout(timeout):
                    await self._heard.wait()
            except TimeoutError:
                # The answer stays in the socket until somebody calls recv, so only a read that
                # lasted all this time shows that there is none.
                if self._reading_since is not None and self._reading_since <= asked:
                    break
        if self._close is None:
            self._failed = True
            self._close = Close(CloseCode.INTERNAL_ERROR, "keepalive ping timeout")
            _wake_threads(connection)

    def _send_ping(self, connection: websocket.WebSocket) -> None:
        # The reader finds out when the connection is lost.
        with suppress(self._client.WebSocketException, OSError):
            connection.ping()

    async def _open(
        self, uri: str, limit: float | None, options: dict[str, Any]
    ) -> websocket.WebSocket:
        socket_class = options.pop("class_", self._client.WebSocket)
        max_size = options.pop("max_size", MAX_MESSAGE_BYTES)
        opening: list[websocket.WebSocket] = []
        abandoned = Event()
        lock = Lock()
        receive = partial(self._receive_frame, max_size)

        class LimitedWebSocket(socket_class):
            def __init__(self, **options: Any) -> None:
                super().__init__(**options)
                opening.append(self)

            @override
            def recv_frame(self) -> object:
                return receive(self, super().recv_frame)

        def open_connection() -> websocket.WebSocket:
            connection = self._client.create_connection(
                uri, timeout=limit, class_=LimitedWebSocket, **options
            )
            connection.settimeout(None)
            with lock:
                if abandoned.is_set():
                    connection.shutdown()
            return connection

        try:
            return await self._in_thread(open_connection)
        except asyncio.CancelledError:
            # The thread cannot be cancelled: end its handshake, or the connection it opened.
            with lock:
                abandoned.set()
                for connection in opening:
                    _wake_threads(connection)
                    if connection.connected:
                        connection.shutdown()
            raise

    def _receive_frame(
        self,
        max_size: int | None,
        connection: websocket.WebSocket,
        receive: Callable[[], websocket.ABNF],
    ) -> websocket.ABNF:
        if max_size is not None:
            _check_next_frame(connection, max_size)
        frame = receive()
        if frame.opcode == self._client.ABNF.OPCODE_CLOSE:
            data = frame.data
            self._received_close = Close.parse(data.encode() if isinstance(data, str) else data)
            # websocket-client answers it before it returns it. A peer that no longer reads
            # would hold that up for as long as a message is being sent.
            self._answering = Timer(SEND_CLOSE_TIMEOUT, _wake_threads, [connection])
            self._answering.start()
        return frame

    @override
    async def send(self, msg: Frame) -> None:
        """Send one frame of the configured type."""
        connection = self._connection
        if self._released:
            raise RpcChannelClosedException("The WebSocket connection is closed.")
        opcodes = self._client.ABNF
        is_binary = self._frame_type == WebSocketFrameType.Binary
        opcode = opcodes.OPCODE_BINARY if is_binary else opcodes.OPCODE_TEXT
        payload = msg.encode() if isinstance(msg, str) else msg
        try:
            await self._in_thread(connection.send, payload, opcode)
        except (
            self._client.WebSocketConnectionClosedException,
            self._client.WebSocketTimeoutException,
            OSError,
        ) as error:
            raise RpcChannelClosedException("The WebSocket connection is closed.") from error

    @override
    async def recv(self) -> Frame | None:
        """Read one frame or return None once the connection is closed."""
        connection = self._connection
        while not self._released:
            self._reading_since = asyncio.get_running_loop().time()
            try:
                frame = await self._in_thread(self._read, connection)
            finally:
                self._reading_since = None
            self._heard.set()
            if frame is None:
                self._release()
                self._report_close()
            if not isinstance(frame, _ControlFrame):
                return frame
        return None

    def _report_close(self) -> None:
        if self._close is not None and not self._close_known:
            self._close_known = True
            close = self._close
            if self._failed and close.code == CloseCode.MESSAGE_TOO_BIG:
                close = _refused_message(close)
            _warn_connection_closed(close)

    def _read(self, connection: websocket.WebSocket) -> Frame | _ControlFrame | None:
        """Block until the next frame. Release the socket when there is none."""
        self._idle.clear()
        try:
            with connection.readlock:
                opcode, received = connection.recv_data(control_frame=True)
            if opcode in {self._client.ABNF.OPCODE_PING, self._client.ABNF.OPCODE_PONG}:
                return _ControlFrame()
            data = bytes(received)
            if opcode == self._client.ABNF.OPCODE_TEXT:
                return data.decode()
            if opcode == self._client.ABNF.OPCODE_BINARY:
                return data
            self._end(connection, Close.parse(data))
        except PayloadTooBig as error:
            self._fail(connection, Close(CloseCode.MESSAGE_TOO_BIG, str(error)))
        except (self._client.WebSocketPayloadException, UnicodeDecodeError):
            self._fail(connection, Close(CloseCode.INVALID_DATA, "invalid UTF-8"))
        except self._client.WebSocketProtocolException:
            self._fail(connection, Close(CloseCode.PROTOCOL_ERROR, "protocol error"))
        except (self._client.WebSocketException, OSError):
            lost = Close(CloseCode.ABNORMAL_CLOSURE, "")
            self._end(connection, self._received_close or lost)
        finally:
            if self._answering is not None:
                self._answering.cancel()
            self._idle.set()
        return None

    def _fail(self, connection: websocket.WebSocket, close: Close) -> None:
        if self._close is None:
            self._failed = True
            self._close = close
            self._send_close(connection, close)
        _discard(connection)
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
        if connection is None:
            return
        if self._close is not None:
            self._report_close()
            # Otherwise another task is closing, and still needs the threads.
            if self._ended.is_set() or self._failed:
                self._release()
            return
        self._close_known = True
        self._close = Close(code, reason)
        sending = self._in_thread(self._send_close, connection, self._close)
        try:
            with suppress(TimeoutError):
                async with asyncio.timeout(CLOSE_TIMEOUT):
                    await asyncio.shield(sending)
                    # recv may have read the answer already.
                    if not self._released:
                        await self._in_thread(self._await_answer, connection)
        finally:
            try:
                # A cancelled close still sends its frame, unless the peer does not read.
                await asyncio.wait({sending}, timeout=SEND_CLOSE_TIMEOUT)
            finally:
                _wake_threads(connection)
                if self._idle.is_set():
                    connection.shutdown()
                self._release()

    def _send_close(self, connection: websocket.WebSocket, close: Close) -> None:
        with suppress(self._client.WebSocketException, OSError):
            connection.send_close(close.code, close.reason)

    def _await_answer(self, connection: websocket.WebSocket) -> None:
        """Read until the peer answers the close frame."""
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
        _check_uri(uri)
        self._websocket = await connect(uri, **connect_kwargs)

    @override
    async def send(self, msg: Frame) -> None:
        """Send one text or binary frame."""
        try:
            await self._connection.send(msg)
        except ConnectionClosed as error:
            raise RpcChannelClosedException("The WebSocket connection is closed.") from error

    @override
    async def recv(self) -> Frame | None:
        """Read one frame or return None once the connection is closed."""
        try:
            return await self._connection.recv()
        except ConnectionClosed as closed:
            self._report_close(closed)
            return None

    def _report_close(self, closed: ConnectionClosed) -> None:
        if self._close_known:
            return
        self._close_known = True
        close = _first_close(closed)
        if close is closed.sent and close.code == CloseCode.MESSAGE_TOO_BIG:
            close = _refused_message(close)
        _warn_connection_closed(close)

    @override
    async def close(self, code: int = 1000, reason: str = "") -> None:
        """Close the connection if it was opened."""
        if self._websocket is None:
            return
        if (closed := self._closed) is not None:
            self._report_close(closed)
            return
        self._close_known = True
        try:
            await self._websocket.close(code, reason)
        except asyncio.CancelledError:
            self._websocket.transport.abort()
            raise


def _is_not_forbidden(error: BaseException) -> bool:
    """Retry connection failures except HTTP 401 and 403 responses."""
    return _status_code(error) not in {401, 403}


class WebSocketRpcClient:
    """Connect to an RPC endpoint and optionally expose local methods to the peer.

    Enter it with ``async with``. Callbacks are async and take the channel.

    Args:
        uri: WebSocket URL of the endpoint.
        methods: Methods the server may call.
        retry_config: Arguments of tenacity.AsyncRetrying. False makes a single attempt. By
            default the client tries until it connects, except after HTTP 401 or 403. An
            error in the configuration always ends the attempts.
        default_response_timeout: Seconds a call waits for its reply, None for no limit.
            A keep-alive ping always has one.
        on_connect: Callbacks for a new connection. One that fails ends the attempt.
        on_disconnect: Callbacks that run once when a connection ended.
        on_error: Callbacks for the error of a failed message, which they also take.
        keep_alive: Seconds between RPC pings, 0 for none. The connection closes when the
            server does not answer one within default_response_timeout, or within 60 seconds
            if that is None or if the server has not answered any ping yet. While other calls
            wait for their replies it stays open, because a server of 0.1.x answers in order.
            Give calls a timeout to find a server that stops during one.
        serializing_socket_cls: Encodes and decodes the messages on top of the transport.
        websocket_client_handler_cls: Transport, WebSocketsClientHandler by default.
        **kwargs: Options for the connect call of the transport's library, such as
            additional_headers for websockets and header for websocket-client.
    """

    DEFAULT_RETRY_CONFIG: ClassVar[dict[str, Any]] = {
        "wait": wait_random_exponential(min=0.1, max=120),
        "retry": retry_if_exception(_is_not_forbidden),
        "reraise": True,
    }
    WAIT_FOR_INITIAL_CONNECTION: float = 1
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
        self.methods: RpcMethodsBase = methods if methods is not None else RpcMethodsBase()
        self.connect_kwargs = kwargs
        self.uri = uri
        self._read_task: asyncio.Task[None] | None = None
        self._keep_alive_task: asyncio.Task[None] | None = None
        self._keep_alive_interval = keep_alive
        self.default_response_timeout = default_response_timeout
        self.retry_config = retry_config if retry_config is not None else self.DEFAULT_RETRY_CONFIG
        # Every connection attempt registers them again.
        self._on_disconnect = list(on_disconnect or [])
        self._on_connect = list(on_connect or [])
        self._on_error = list(on_error or [])
        self._serializing_socket_cls = serializing_socket_cls
        self._websocket_client_handler_cls = websocket_client_handler_cls
        self.ws: SimpleWebSocket[RpcMessage, object] | None = None
        self._channel: RpcChannel | None = None
        self._connecting: asyncio.Task[Self] | None = None
        self._misconfigured = False
        self._server_is_starting = False

    @property
    def channel(self) -> RpcChannel:
        """Return the active channel after entering this client's context."""
        if self._channel is None:
            raise RuntimeError("Use the RPC client in an async with block before making calls.")
        return self._channel

    async def __connect__(self) -> Self:
        self._misconfigured = True
        ws = self._serializing_socket_cls(self._websocket_client_handler_cls())
        channel = RpcChannel(
            self.methods, ws, default_response_timeout=self.default_response_timeout
        )
        channel.register_connect_handler(self._on_connect)
        channel.register_disconnect_handler(self._on_disconnect)
        channel.register_error_handler(self._on_error)
        try:
            await ws.connect(self.uri, **self.connect_kwargs)
        except Exception as error:
            # An unknown option is a TypeError. An invalid URI can also be the target of a
            # redirect, for example the page of a proxy during maintenance.
            self._misconfigured = isinstance(error, TypeError) or (
                isinstance(error, InvalidURI) and error.uri == self.uri
            )
            _warn_connection_failure(error)
            raise
        self._misconfigured = False
        self.ws = ws
        self._channel = channel
        self._read_task = asyncio.create_task(self.reader())
        self._read_task.add_done_callback(_mark_as_reported)
        try:
            await self._set_up(channel)
        except asyncio.CancelledError:
            await self._abort()
            raise
        except Exception as error:
            await self._fail(channel, error)
            raise
        return self

    async def _set_up(self, channel: RpcChannel) -> None:
        """Wait for the RPC ping and the connect callbacks while the connection lasts."""

        async def get_ready() -> None:
            await self.wait_on_rpc_ready()
            self._start_keep_alive_task()
            await channel.on_connect()

        ready = asyncio.create_task(get_ready())
        closed = asyncio.create_task(channel.wait_until_closed())
        try:
            await asyncio.wait({ready, closed}, return_when=asyncio.FIRST_COMPLETED)
            if closed.done():
                raise RpcChannelClosedException(
                    f"The connection closed before it was ready (code {channel.close_code})."
                )
            ready.result()
        finally:
            ready.cancel()
            closed.cancel()
            await asyncio.gather(ready, closed, return_exceptions=True)

    async def _fail(self, channel: RpcChannel, error: Exception) -> None:
        """Close after a failed attempt and make sure that it logs one line."""
        lost = (
            channel.isClosed()
            or channel.socket.close_code is not None
            or isinstance(error, RpcChannelClosedException)
        )
        if not lost:
            await channel.close_after(error)
        await self.close()
        if lost and (channel.close_code is None or channel.close_code in NORMAL_CLOSE_CODES):
            _warn_connection_failure(error)

    async def _drop_socket(self) -> None:
        """Send a close frame without waiting for the answer of the peer."""
        if self.ws is not None:
            with suppress(TimeoutError):
                async with asyncio.timeout(0):
                    await self.ws.close()

    async def _abort(self) -> None:
        """Close because of a cancellation, so without waiting for the peer."""
        try:
            await self._drop_socket()
        finally:
            await self.close()

    async def _connect(self) -> Self:
        if self.retry_config is False:
            return await self.__connect__()
        config = dict(self.retry_config)
        config["retry"] = self._retry_if_useful(config.get("retry", retry_if_exception_type()))
        return await AsyncRetrying(**config)(self.__connect__)

    def _retry_if_useful(
        self, retry: Callable[[RetryCallState], bool | Awaitable[bool]]
    ) -> Callable[[RetryCallState], Awaitable[bool]]:
        """Let a cancellation or a configuration error end the attempts, whatever ``retry`` says."""

        async def predicate(state: RetryCallState) -> bool:
            if state.outcome is not None and state.outcome.failed:
                # Tenacity passes a cancellation to the predicate as a failure.
                cancelled = not isinstance(state.outcome.exception(), Exception)
                if cancelled or self._misconfigured:
                    return False
            decision = retry(state)
            return bool(await decision if isawaitable(decision) else decision)

        return predicate

    async def __aenter__(self) -> Self:
        self._connecting = asyncio.create_task(self._connect())
        try:
            return await self._connecting
        except asyncio.CancelledError:
            if _is_cancelled():
                await self._abort()
                raise
            raise RpcChannelClosedException("The client was closed while connecting.") from None
        finally:
            self._connecting = None

    async def __aexit__(
        self, _type: object = None, error: BaseException | None = None, _traceback: object = None
    ) -> None:
        if isinstance(error, asyncio.CancelledError):
            await self._abort()
        else:
            await self.close()

    async def close(self) -> None:
        """Close the transport and stop background work on all exit paths.

        A connection attempt in another task ends with RpcChannelClosedException.
        """
        connecting = self._connecting
        if connecting is not None and connecting is not asyncio.current_task():
            connecting.cancel()
            await asyncio.wait({connecting})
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
            # A reader waits for the methods and callbacks that it runs, not the reverse. That
            # includes other clients: two that close each other would wait forever.
            if not _runs_for_a_connection():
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
        _reading.set(asyncio.current_task())
        try:
            await self.channel.serve()
        finally:
            self._cancel_keep_alive_task()
            if not _is_cancelled():
                await self.channel.close()
            elif not self.channel.isClosed():
                # Otherwise a disconnect callback that closes the client may wait for this task.
                await self._drop_socket()
                await self.channel.close()

    async def _keep_alive(self) -> None:
        try:
            while True:
                await asyncio.sleep(self._keep_alive_interval)
                await self._check_server()
        except RpcChannelClosedException:
            # The reader reports how the connection ended.
            return
        except Exception as error:  # noqa: BLE001 - any failure ends the connection.
            get_logger("RPC_CLIENT").warning(f"RPC keep-alive failed ({type(error).__name__})")
            await self.channel.close(INTERNAL_ERROR, "keep-alive failed")

    async def _check_server(self) -> None:
        """Raise TimeoutError if the server does not answer a ping and runs no call either."""
        limit = self.channel.default_response_timeout
        if limit is None or self._server_is_starting:
            limit = max(limit or 0, KEEP_ALIVE_TIMEOUT)
        answer = asyncio.create_task(self._ping(timeout=None))
        answer.add_done_callback(_mark_as_reported)
        try:
            while not answer.done():
                calls_wait = self._calls_wait()
                await asyncio.wait({answer}, timeout=limit)
                # A server of 0.1.x answers after the calls that came before, and may not even
                # read until then.
                if not (answer.done() or calls_wait or self._calls_wait()):
                    raise TimeoutError
            await answer
            self._server_is_starting = False
        finally:
            answer.cancel()

    def _calls_wait(self) -> bool:
        waiting = self.channel._awaited  # noqa: SLF001 - the client owns its channel.
        return any(promise.request.method != "_ping_" for promise in waiting)

    async def wait_on_rpc_ready(self) -> None:
        """Wait until the server answers an RPC ping, for 5 seconds at most.

        It answers after its on_connect callbacks, which may take longer than that.
        """
        self._server_is_starting = False
        limit = self.WAIT_FOR_INITIAL_CONNECTION * self.MAX_CONNECTION_ATTEMPTS
        try:
            async with asyncio.timeout(limit):
                await self._ping(timeout=None)
        except TimeoutError:
            self._server_is_starting = True
            get_logger("RPC_CLIENT").warning("The server has not answered the first RPC ping yet")

    async def ping(self) -> RpcResponse[Any]:
        """Send an RPC health check and verify the reply."""
        return await self._ping(timeout=DEFAULT_TIMEOUT)

    async def _ping(self, timeout: Timeout) -> RpcResponse[Any]:
        return _check_pong(await self.channel.call("_ping_", timeout=timeout))

    def _cancel_keep_alive_task(self) -> None:
        if self._keep_alive_task is not None:
            self._keep_alive_task.cancel()
            self._keep_alive_task = None

    def _start_keep_alive_task(self) -> None:
        if self._keep_alive_interval > 0:
            self._keep_alive_task = asyncio.create_task(self._keep_alive())

    async def wait_on_reader(self) -> None:
        """Wait until the connection ends and propagate the errors of the reader."""
        if self._read_task is None:
            return
        try:
            await self._read_task
        except asyncio.CancelledError:
            # close() in another task cancels the reader, not the task that waits here.
            if _is_cancelled():
                raise

    async def call(
        self,
        name: str,
        args: Mapping[str, object] | None = None,
        timeout: Timeout = DEFAULT_TIMEOUT,
    ) -> RpcResponse[Any]:
        """Call a method of the server and wait for its response, as RpcChannel.call does."""
        return await self.channel.call(name, args, timeout=timeout)

    @property
    def other(self) -> RpcCaller:
        """Expose remote methods as awaitable calls."""
        return self.channel.other
