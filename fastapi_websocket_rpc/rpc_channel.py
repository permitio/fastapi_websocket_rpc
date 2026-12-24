"""Bidirectional RPC request dispatch and response correlation."""

from __future__ import annotations

import asyncio
import json
from collections.abc import (
    AsyncGenerator,
    Awaitable,
    Callable,
    Generator,
    Iterable,
    Iterator,
    Mapping,
)
from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar
from functools import cached_property, partial
from inspect import (
    Signature,
    getattr_static,
    isfunction,
    ismethod,
    signature,
)
from sys import getsizeof
from typing import TYPE_CHECKING, Any, NoReturn, get_type_hints
from weakref import WeakKeyDictionary

from pydantic import ConfigDict, TypeAdapter, ValidationError

from fastapi_websocket_rpc.logger import describe_error, get_logger
from fastapi_websocket_rpc.rpc_methods import (
    EXPOSED_BUILT_IN_METHODS,
    NoResponse,
    RpcMethodsBase,
)
from fastapi_websocket_rpc.schemas import RpcMessage, RpcRequest, RpcResponse
from fastapi_websocket_rpc.simplewebsocket import JsonSerializingWebSocket
from fastapi_websocket_rpc.utils import gen_uid

if TYPE_CHECKING:
    from fastapi_websocket_rpc.simplewebsocket import Frame, SimpleWebSocket

POLICY_VIOLATION = 1008
INTERNAL_ERROR = 1011
# RFC 6455 reserves the other codes, among them 1005, 1006 and 1015, which are never sent.
CLOSE_CODES = {*range(1000, 1004), *range(1007, 1015), *range(3000, 5000)}
# A close frame has 125 bytes, two of them for the code.
MAX_CLOSE_REASON_BYTES = 123
# A peer that does not read its messages never gets the close frame.
CLOSE_TIMEOUT_SECONDS = 20

# Requests wait for their turn in memory. Each counts as what it holds plus the overhead.
REQUEST_OVERHEAD_BYTES = 1024
# Past this size the channel stops reading, unless a local call waits for its reply.
PAUSE_READING_BYTES = 16 * 1024 * 1024
# Past this size the channel refuses the peer.
MAX_BACKLOG_BYTES = 128 * 1024 * 1024
# A turn of the event loop costs as much as a quick request, so not every request gets one.
TURN_SECONDS = 0.001
# Decoding a message of this size again costs more than a turn.
LARGE_FRAME_BYTES = 4096


# Released peers receive this name for every string annotation and for types without a name.
UNKNOWN_TYPE = "unknown-type"

# The peer chooses the name of the method that it calls.
MAX_LOGGED_METHOD_NAME = 64


class DEFAULT_TIMEOUT:
    """Use the channel timeout, distinct from None, which disables deadlines."""


class RemoteValueError(ValueError):
    """A peer returned an invalid value."""


class RpcException(Exception):
    """An error occurred while handling an RPC."""


class RpcChannelClosedException(RpcException):
    """The channel closed before the message was sent or its reply arrived."""


def _check_close_code(code: int) -> None:
    if code not in CLOSE_CODES:
        raise ValueError(
            f"A close frame cannot carry the code {code}. Use 1000 to 1003, 1007 to 1014 "
            "or 3000 to 4999."
        )


class RpcRefusedError(RpcException):
    """Refuse the peer: end the connection and tell the peer why.

    Raise it from an exposed method, an on_connect or an on_error callback.

    Args:
        reason: Text for the peer. It is also logged. A close frame carries at most
            123 UTF-8 bytes of it.
        code: WebSocket status code of the close frame.

    Raises:
        ValueError: A close frame cannot carry the code.
    """

    def __init__(self, reason: str, code: int = POLICY_VIOLATION) -> None:
        _check_close_code(code)
        super().__init__(reason)
        self.reason = reason
        self.code = code


class UnknownMethodException(RpcRefusedError):
    """A requested method was not exposed."""


class RpcPromise:
    """Track completion of an outbound request.

    Args:
        request: The request, which needs a call ID.
        on_change: Learns whether something waits for the missing reply.
    """

    def __init__(
        self,
        request: RpcRequest,
        on_change: Callable[[RpcPromise, bool], None] | None = None,
    ) -> None:
        if request.call_id is None:
            raise ValueError("An outgoing RPC request requires a call ID.")
        self.request = request
        self.call_id: str = request.call_id
        self._event = asyncio.Event()
        self._waiting = 0
        self._on_change = on_change

    def set(self) -> None:
        """Signal that the channel has received a response."""
        self._event.set()
        self._report()

    async def wait(self) -> bool:
        """Wait for a response or channel closure."""
        with self.expected():
            return await self._event.wait()

    @contextmanager
    def expected(self) -> Generator[None]:
        """Let the channel read on during the block, although too many requests wait."""
        self._waiting += 1
        self._report()
        try:
            yield
        finally:
            self._waiting -= 1
            self._report()

    def _report(self) -> None:
        if self._on_change is not None:
            self._on_change(self, self._waiting > 0 and not self._event.is_set())


class RpcProxy:
    """Invoke one named remote method with keyword arguments."""

    def __init__(self, channel: RpcChannel, method_name: str) -> None:
        self.method_name = method_name
        self.channel = channel

    async def __call__(self, **kwargs: object) -> RpcResponse[Any]:
        """Forward keyword arguments to the remote method."""
        return await self.channel.call(self.method_name, args=kwargs)


class RpcCaller:
    """Resolve remote method names as attributes of channel.other."""

    def __init__(self, channel: RpcChannel, methods: RpcMethodsBase | None = None) -> None:
        self._channel = channel
        self._methods = methods

    def __getattr__(self, name: str) -> RpcProxy:
        if name.startswith("_") and name not in EXPOSED_BUILT_IN_METHODS:
            raise AttributeError(name)
        if self._methods is not None and _find_method(self._methods, name) is None:
            raise AttributeError(name)
        return RpcProxy(self._channel, name)


def _without_partial(method: object) -> object:
    while isinstance(method, partial):
        method = method.func
    return method


def _find_method(methods: RpcMethodsBase, name: str) -> Callable[..., Any] | None:
    """Return the function or method with this name, None for any other attribute."""
    # Looking a property up would run it.
    if isinstance(getattr_static(type(methods), name, None), property | cached_property):
        return None
    method = getattr(methods, name, None)
    function = _without_partial(method)
    return method if isfunction(function) or ismethod(function) else None


def _return_annotation(method: Callable[..., object]) -> object:
    try:
        return signature(method).return_annotation
    except NameError:
        # Python 3.14 evaluates annotations here, and TYPE_CHECKING-only names are missing.
        return UNKNOWN_TYPE


class _ReturnType:
    """What the return annotation of a method decides about its replies."""

    def __init__(self, method: Callable[..., object]) -> None:
        self.annotation = _return_annotation(method)
        self.warned_about_text = False
        self.hint: Any = self.annotation
        if self.annotation is Signature.empty:
            self.hint = str
        elif isinstance(self.annotation, str):
            try:
                self.hint = get_type_hints(_without_partial(method))["return"]
            except NameError:
                # TYPE_CHECKING-only imports can leave unrelated argument annotations unresolved.
                self.hint = Any

    @cached_property
    def adapter(self) -> TypeAdapter[Any]:
        return TypeAdapter(self.hint)


# As for "-> Any", but NaN and the infinities outside a model do not silently become null.
_any_value = TypeAdapter[Any](Any, config=ConfigDict(ser_json_inf_nan="constants"))


def _to_json_value(value: object) -> object:
    """Return the value as a peer decodes it, or raise ValueError if JSON cannot carry it.

    An iterator, such as an open file, is refused and not consumed. One inside another value
    is consumed.
    """
    if isinstance(value, Iterator):
        raise ValueError("Encoding an iterator would consume it.")  # noqa: TRY004

    def refuse(constant: str) -> NoReturn:
        raise ValueError(f"JSON has no {constant}.")

    return json.loads(_any_value.dump_json(value), parse_constant=refuse)


# Reading an annotation takes longer than the rest of a quick request, so do it once.
_return_types: WeakKeyDictionary[Callable[..., object], _ReturnType] = WeakKeyDictionary()


def _return_type_of(method: Callable[..., object]) -> _ReturnType:
    function = _without_partial(method)
    function = getattr(function, "__func__", function)
    if not isfunction(function):
        return _ReturnType(method)
    known = _return_types.get(function)
    if known is None:
        known = _return_types[function] = _ReturnType(method)
    return known


def _unannotated_result(
    request: RpcRequest, result: object, declared: _ReturnType
) -> tuple[object, str]:
    """Return what the caller gets from a method without a return annotation, and its type."""
    if request.typed_results:
        try:
            return _to_json_value(result), Any.__name__
        except ValueError:
            # A lone surrogate is one of the values that JSON cannot carry.
            return str(result).encode(errors="replace").decode(), str.__name__
    text = str(result)
    if type(result) is not str and not declared.warned_about_text:
        declared.warned_about_text = True
        get_logger("RPC_CHANNEL").warning(
            f"RPC method {request.method!r} has no return annotation, and its result was sent as "
            "text because the peer did not ask for typed results. Versions before 1.0 and clients "
            "of your own may not do so. Annotate the method, or send typed_results in the requests."
        )
    return text, str.__name__


OnConnectCallback = Callable[["RpcChannel"], Awaitable[object]]
OnDisconnectCallback = Callable[["RpcChannel"], Awaitable[object]]
OnErrorCallback = Callable[["RpcChannel", Exception], Awaitable[object]]
Timeout = float | None | type[DEFAULT_TIMEOUT]

# The task that runs the disconnect callbacks to which the current code belongs.
_disconnecting: ContextVar[asyncio.Task[Any] | None] = ContextVar("_disconnecting", default=None)


def _cut_reason(reason: str) -> str:
    encoded = reason.encode(errors="replace")[:MAX_CLOSE_REASON_BYTES]
    return encoded.decode(errors="ignore")


def _is_cancelled() -> bool:
    task = asyncio.current_task()
    return task is not None and task.cancelling() > 0


async def _run_application_code(
    function: Callable[..., Awaitable[object]], *args: object, **kwargs: object
) -> None:
    """Await a method or a callback and raise the error that made it fail.

    That is the first one of a task group. Ending as cancelled on its own is an error too:
    otherwise the task that runs it would end without one, and nobody would notice.
    """
    try:
        await function(*args, **kwargs)
    except asyncio.CancelledError as error:
        if _is_cancelled():
            raise
        raise RpcException("A method or callback ended as cancelled.") from error
    except ExceptionGroup as group:
        first = _first_error(group)
    else:
        return
    raise first


def _first_error(group: ExceptionGroup[Exception]) -> Exception:
    error = group.exceptions[0]
    return _first_error(error) if isinstance(error, ExceptionGroup) else error


def _count_cancellations() -> int:
    task = asyncio.current_task()
    return 0 if task is None else task.cancelling()


def _decoded_size(request: RpcRequest) -> int:
    """Estimate the memory of a request, exactly enough to compare it with the limit."""
    size = 0
    parts: list[object] = [request.method, request.call_id, request.arguments]
    # The limit also ends a value that contains itself.
    while parts and size <= MAX_BACKLOG_BYTES:
        part = parts.pop()
        size += getsizeof(part)
        if isinstance(part, dict):
            parts.extend(part)
            parts.extend(part.values())
        elif isinstance(part, (list, tuple, set, frozenset)):
            parts.extend(part)
    return size


class _Backlog:
    """Requests that wait for their turn, in order.

    One that waits is kept as its frame if possible, because the decoded form takes more
    memory.
    """

    def __init__(self) -> None:
        self._requests: asyncio.Queue[tuple[RpcRequest | Frame, int]] = asyncio.Queue()
        self._bytes = 0
        self._changed = asyncio.Event()
        self._worker_is_idle = False

    def put(self, request: RpcRequest, frame: Frame | None) -> None:
        if self._worker_is_idle:
            self._worker_is_idle = False
            self._requests.put_nowait((request, 0))
            return
        waiting = request if frame is None else frame
        size = _decoded_size(request) if frame is None else getsizeof(frame)
        size += REQUEST_OVERHEAD_BYTES
        # A single request is never too much: the transport limits the size of a message.
        if self._bytes and self._bytes + size > MAX_BACKLOG_BYTES:
            raise RpcRefusedError("too many requests are waiting")
        self._bytes += size
        self._requests.put_nowait((waiting, size))

    async def get(self) -> RpcRequest:
        self._worker_is_idle = self._requests.empty()
        waiting, size = await self._requests.get()
        self._bytes -= size
        self.notify()
        if isinstance(waiting, RpcRequest):
            return waiting
        return RpcRequest.model_validate(json.loads(waiting)["request"])

    def is_empty(self) -> bool:
        return self._requests.empty()

    def is_full(self) -> bool:
        return self._bytes >= PAUSE_READING_BYTES

    def notify(self) -> None:
        """Wake the reader, which then checks again whether it may go on."""
        self._changed.set()

    async def wait_for_change(self) -> None:
        self._changed.clear()
        await self._changed.wait()


class RpcChannel:
    """Dispatch local methods and correlate responses for a single WebSocket connection.

    Args:
        methods: Methods the peer may call. The channel works on a copy of the object.
        socket: Transport of RPC messages, such as a JsonSerializingWebSocket.
        channel_id: ID of this side, random by default.
        default_response_timeout: Seconds a call waits for its reply, None for no limit.
        sync_channel_id: Ask the peer for its ID, for get_other_channel_id.
        **kwargs: Values for the context property.

    Attributes:
        close_code: WebSocket status code the connection ended with. None while it is open,
            and when the transport does not know it.
        close_reason: Reason the connection ended with, None in the same cases.
    """

    def __init__(
        self,
        methods: RpcMethodsBase,
        socket: SimpleWebSocket[RpcMessage, object],
        channel_id: str | None = None,
        default_response_timeout: float | None = None,
        sync_channel_id: bool = False,
        **kwargs: Any,
    ) -> None:
        self.methods: RpcMethodsBase = methods._copy_()
        self.methods._set_channel_(self)
        self.requests: dict[str, RpcPromise] = {}
        self.responses: dict[str, RpcResponse[Any]] = {}
        self.socket = socket
        self.default_response_timeout = default_response_timeout
        self.id: str = channel_id if channel_id is not None else gen_uid()
        self._sync_channel_id = sync_channel_id
        self._remote_id: asyncio.Task[str] | None = None
        self.other: RpcCaller = RpcCaller(self)
        self._connect_handlers: list[OnConnectCallback] = []
        self._disconnect_handlers: list[OnDisconnectCallback] = []
        self._error_handlers: list[OnErrorCallback] = []
        self._closed = asyncio.Event()
        self._socket_released = asyncio.Event()
        self._backlog = _Backlog()
        self._awaited: set[RpcPromise] = set()
        self._accepts_requests = False
        self._pong: asyncio.Task[None] | None = None
        self._methods_without_reply: set[str] = set()
        self._failed_method: str | None = None
        self._send_lock = asyncio.Lock()
        self._waiting_sends: set[asyncio.Timeout] = set()
        self._send_failed = False
        self._stopped_reading = False
        self._disconnect_task: asyncio.Task[None] | None = None
        self.close_code: int | None = None
        self.close_reason: str | None = None
        self._context: dict[str, Any] = kwargs

    @property
    def context(self) -> dict[str, Any]:
        """Access connection-specific values provided by the endpoint."""
        return self._context

    async def get_other_channel_id(self) -> str:
        """Return the peer's channel ID after connection with synchronization enabled.

        Raises:
            RpcChannelClosedException: The channel closed before the ID arrived.
            TimeoutError: The peer did not send it within the response timeout of the channel.
            RemoteValueError: The peer sent something else.
        """
        if self._remote_id is None:
            raise RuntimeError("Connect with sync_channel_id=True to retrieve the peer ID.")
        await asyncio.wait([self._remote_id])
        if self._remote_id.cancelled():
            raise RpcChannelClosedException("The channel closed before the peer sent its ID.")
        return self._remote_id.result()

    def get_return_type(self, method: Callable[..., object]) -> object:
        """Resolve the method's annotated return type, defaulting to text."""
        return _return_type_of(method).hint

    async def send(self, data: RpcMessage) -> None:
        """Send an envelope to the peer, after those whose send started earlier.

        Raises:
            RpcChannelClosedException: The channel closed before the envelope was sent.
        """
        if self.isClosed():
            raise RpcChannelClosedException("Cannot send on a closed channel.")
        try:
            # A congested transport can wake its senders in any order.
            async with self._until_closed(), self._send_lock:
                await self.socket.send(data)
        except RpcChannelClosedException:
            self._send_failed = True
            self._backlog.notify()
            raise

    @asynccontextmanager
    async def _until_closed(self) -> AsyncGenerator[None]:
        """End the block with RpcChannelClosedException as soon as the channel closes."""
        deadline = asyncio.timeout(None)
        try:
            async with deadline:
                self._waiting_sends.add(deadline)
                try:
                    yield
                finally:
                    self._waiting_sends.discard(deadline)
        except TimeoutError as error:
            if not deadline.expired():
                raise
            raise RpcChannelClosedException(
                "The channel closed before the message was sent."
            ) from error

    async def receive(self) -> object | None:
        """Receive a decoded message from the transport."""
        return await self.socket.recv()

    async def close(self, code: int = 1000, reason: str = "") -> None:
        """Wake waiting callers, close the transport and wait for the disconnect callbacks.

        Closing a closed channel only waits for its disconnect callbacks. The transport gets
        20 seconds to close, then the channel ends without it.

        Args:
            code: WebSocket status code for the peer.
            reason: Text for the peer, cut to 123 UTF-8 bytes.

        Raises:
            ValueError: A close frame cannot carry the code. The channel stays open.
        """
        _check_close_code(code)
        try:
            if not self.isClosed():
                reason = _cut_reason(reason)
                self._mark_closed(code, reason)
                try:
                    async with asyncio.timeout(CLOSE_TIMEOUT_SECONDS):
                        await self.socket.close(code, reason)
                except TimeoutError:
                    get_logger("RPC_CHANNEL").debug("The transport did not close in time")
                finally:
                    self._socket_released.set()
        finally:
            await self.on_disconnect()

    def _mark_closed(self, code: int | None, reason: str | None) -> None:
        if self.isClosed():
            return
        if self.socket.close_code is not None:
            code, reason = self.socket.close_code, self.socket.close_reason
        self.close_code = code
        self.close_reason = reason
        self._closed.set()
        self._backlog.notify()
        self._end_calls()
        for deadline in self._waiting_sends:
            deadline.reschedule(asyncio.get_running_loop().time())

    def _end_calls(self) -> None:
        """Wake the calls that wait and refuse new ones: no reply can arrive any more."""
        self._stopped_reading = True
        for promise in self.requests.values():
            promise.set()

    def isClosed(self) -> bool:
        """Return whether this channel has disconnected."""
        return self._closed.is_set()

    async def wait_until_closed(self) -> bool:
        """Wait until the channel closes."""
        return await self._closed.wait()

    async def serve(self, *, connect: bool = False) -> None:
        """Read replies even while a local method awaits an RPC on the same socket.

        One worker runs the requests in order, however many arrive at once. Only a ping
        overtakes them, unless the methods object has a ``_ping_`` of its own. The channel
        reads ahead, so that replies and WebSocket pings do not wait behind requests. Past
        16 MiB of waiting requests it stops reading until some of them ran. While a local
        call waits for its reply it reads on, and refuses the peer past 128 MiB.

        A request that waits keeps its frame and is decoded again for its turn. With a
        custom serializing socket or receive() it keeps the decoded message, which counts
        with its larger size.

        An error of a method or a connect callback closes the channel, then is raised here.
        After a pydantic ValidationError of a method the caller only gets no reply.
        """
        cancellations = _count_cancellations()
        try:
            async with asyncio.TaskGroup() as tasks:
                worker = tasks.create_task(self._run_requests(connect=connect))
                reader = tasks.create_task(self._read(tasks))
                released = tasks.create_task(self._socket_released.wait())
                await asyncio.wait([reader, released], return_when=asyncio.FIRST_COMPLETED)
                for task in (worker, reader, released, self._pong):
                    if task is not None:
                        task.cancel()
        except ExceptionGroup as group:
            error = _first_error(group)
        else:
            return
        if _count_cancellations() > cancellations:
            # A method failed while it was cancelled. The task group drops the cancellation
            # before Python 3.13. Later versions cancel this task again, at its next await.
            await asyncio.sleep(0)
            raise asyncio.CancelledError
        await self.close_after(error)
        raise error

    async def _read(self, tasks: asyncio.TaskGroup) -> None:
        try:
            while (message := await self._receive_message()) is not None:
                if message.response is not None:
                    await self.on_response(message.response)
                if message.request is not None:
                    if self._can_answer_now(message.request):
                        self._pong = tasks.create_task(self._answer_ping(message.request))
                    else:
                        await self._enqueue(message.request)
                # Otherwise it stays in memory until the next message arrives.
                del message
                while self._backlog.is_full() and not self._awaited and not self._is_over():
                    await self._backlog.wait_for_change()
        finally:
            # A cancelled method may wait for a call of its own before it ends.
            self._end_calls()

    def _can_answer_now(self, request: RpcRequest) -> bool:
        """Return whether the request is a ping that need not wait for its turn."""
        if request.method != "_ping_" or not self._accepts_requests:
            return False
        if self._pong is not None and not self._pong.done():
            # Answers must not pile up for a peer that does not read them.
            return False
        return getattr(self.methods._ping_, "__func__", None) is RpcMethodsBase._ping_

    async def _answer_ping(self, ping: RpcRequest) -> None:
        # Not in the reader, which has to go on while the peer does not read the answer.
        try:
            await self._dispatch(ping)
        except RpcChannelClosedException:
            if not self._is_ending():
                raise

    async def _enqueue(self, request: RpcRequest) -> None:
        frame = self._received_frame()
        try:
            self._backlog.put(request, frame)
        except RpcRefusedError as refusal:
            await self._stop_reading(refusal)
            raise
        if frame is not None and len(frame) >= LARGE_FRAME_BYTES:
            # A quick method ends in this turn, and the next request need not wait.
            await asyncio.sleep(0)

    def _received_frame(self) -> Frame | None:
        """Return the frame of the last message if it is certain how to decode it again."""
        socket = self.socket
        # A subclass can change what recv returns, or decode with a state.
        if type(socket) is not JsonSerializingWebSocket:
            return None
        # ty does not consider that a subclass of this channel can override the method.
        if type(self).receive is not RpcChannel.receive:  # ty: ignore[redundant-condition-strict]
            return None
        return socket.received_frame

    def _expect_reply(self, promise: RpcPromise, expected: bool) -> None:
        if expected:
            self._awaited.add(promise)
            self._backlog.notify()
        else:
            self._awaited.discard(promise)

    async def _run_requests(self, *, connect: bool) -> None:
        try:
            if connect:
                await self.on_connect()
            self._accepts_requests = True
            loop = asyncio.get_running_loop()
            turn_ends = loop.time() + TURN_SECONDS
            # A method or callback may have ignored that the connection ended.
            while not _is_cancelled():
                await self._dispatch(await self._backlog.get())
                # Quick requests may never suspend. Let the reader and other tasks run.
                if not self._backlog.is_empty() and loop.time() >= turn_ends:
                    await asyncio.sleep(0)
                    turn_ends = loop.time() + TURN_SECONDS
        except RpcChannelClosedException:
            # A peer that left is no error. The reader learns how the connection ended.
            if not self._is_ending():
                raise

    def _is_over(self) -> bool:
        return self.isClosed() or self._send_failed or self.socket.close_code is not None

    def _is_ending(self) -> bool:
        return self._stopped_reading or self._is_over()

    async def close_after(self, error: Exception) -> None:
        """Close the channel because of an error, unless the connection is over already.

        Logs one warning. serve() and on_message() do this themselves.

        Args:
            error: The peer gets the code and reason of an RpcRefusedError. For any other
                error it gets 1011 and a generic reason, never the text of the error.
        """
        if self._is_over():
            return
        if isinstance(error, RpcRefusedError):
            code, reason = error.code, error.reason
            method = "" if self._failed_method is None else f" in method {self._failed_method!r}"
            summary = f"RPC connection refused ({code}){method}: {_cut_reason(reason)!r}"
        else:
            code, reason = INTERNAL_ERROR, "internal error"
            summary = f"RPC connection failed {describe_error(error, self._failed_method)}"
        get_logger("RPC_CHANNEL").warning(summary)
        await self.close(code, reason)

    async def on_message(self, data: object) -> None:
        """Dispatch a decoded RPC envelope.

        An error is passed to the error callbacks, closes the channel and is raised.
        """
        try:
            try:
                message = RpcMessage.model_validate(data)
            except ValueError as error:
                await self._refuse_malformed(error)
            if message.response is not None:
                await self.on_response(message.response)
            if message.request is not None:
                await self._dispatch(message.request)
        except Exception as error:
            await self.close_after(error)
            raise

    async def _receive_message(self) -> RpcMessage | None:
        try:
            data = await self.receive()
            return None if data is None else RpcMessage.model_validate(data)
        except ValueError as error:
            await self._refuse_malformed(error)

    async def _refuse_malformed(self, error: ValueError) -> NoReturn:
        await self._stop_reading(error)
        raise RpcRefusedError("a message is not an RPC message") from error

    async def _stop_reading(self, error: Exception) -> None:
        # A callback must not wait for a reply either.
        self._end_calls()
        await self._notify_error(error)

    async def _dispatch(self, message: RpcRequest) -> None:
        try:
            try:
                await _run_application_code(self.on_request, message)
            except ValidationError as error:
                # Released peers keep the connection here. Closing it would make them reconnect
                # and repeat the call.
                if message.method not in self._methods_without_reply:
                    self._methods_without_reply.add(message.method)
                    get_logger("RPC_CHANNEL").warning(
                        f"RPC method {message.method!r} sent no reply (ValidationError)"
                    )
                await self._notify_error(error)
            except Exception as error:
                if not (isinstance(error, RpcChannelClosedException) and self._is_ending()):
                    await self._notify_error(error)
                raise
        except Exception:
            # Not earlier: the reader can end the connection while the error callbacks run.
            self._failed_method = message.method[:MAX_LOGGED_METHOD_NAME]
            raise

    async def _notify_error(self, error: Exception) -> None:
        """Run the error callbacks, which can only replace ``error`` by a refusal."""
        try:
            await self.on_error(error)
        except RpcRefusedError:
            raise
        except Exception as failure:  # noqa: BLE001 - the first error ends the connection.
            get_logger("RPC_CHANNEL").error(
                f"An RPC error callback failed {describe_error(failure)}"
            )

    def register_connect_handler(
        self, callbacks: Iterable[OnConnectCallback] | None = None
    ) -> None:
        """Register callbacks for a new connection."""
        if callbacks is not None:
            self._connect_handlers.extend(callbacks)

    def register_disconnect_handler(
        self, callbacks: Iterable[OnDisconnectCallback] | None = None
    ) -> None:
        """Register callbacks for channel closure."""
        if callbacks is not None:
            self._disconnect_handlers.extend(callbacks)

    def register_error_handler(self, callbacks: Iterable[OnErrorCallback] | None = None) -> None:
        """Register callbacks for errors while processing a message."""
        if callbacks is not None:
            self._error_handlers.extend(callbacks)

    async def on_handler_event(
        self, handlers: Iterable[Callable[..., Awaitable[object]]], *args: object, **kwargs: object
    ) -> None:
        """Run async handlers concurrently. An error cancels the others and is raised."""
        try:
            async with asyncio.TaskGroup() as tasks:
                for callback in handlers:
                    tasks.create_task(_run_application_code(callback, *args, **kwargs))
        except ExceptionGroup as group:
            error = _first_error(group)
        else:
            return
        raise error

    async def on_connect(self) -> None:
        """Start peer ID synchronization if enabled, then notify connection handlers."""
        if self._sync_channel_id:
            self._remote_id = asyncio.create_task(self._get_other_channel_id())
        await self.on_handler_event(self._connect_handlers, self)

    async def _get_other_channel_id(self) -> str:
        response = await self.call("_get_channel_id_")
        if not isinstance(response.result, str) or not response.result:
            raise RemoteValueError("The peer did not return a valid channel ID.")
        return response.result

    async def on_disconnect(self) -> None:
        """Release waiting callers and run the disconnect callbacks once per connection.

        Every caller waits until the callbacks end, except a disconnect callback of this or
        another channel: two channels that close each other would wait forever. The callbacks
        finish even if a caller is cancelled. One that fails is logged.
        """
        self._mark_closed(None, None)
        if self._disconnect_task is None:
            self._disconnect_task = asyncio.create_task(self._run_disconnect_handlers())
        running = _disconnecting.get()
        if running is None or running.done():
            await asyncio.shield(self._disconnect_task)

    async def _run_disconnect_handlers(self) -> None:
        # An eager task starts before on_disconnect can save it, and a callback may need it.
        self._disconnect_task = asyncio.current_task()
        _disconnecting.set(self._disconnect_task)
        if self._remote_id is not None:
            self._remote_id.cancel()
            await asyncio.gather(self._remote_id, return_exceptions=True)

        async def run(callback: OnDisconnectCallback) -> None:
            try:
                await _run_application_code(callback, self)
            except Exception as error:  # noqa: BLE001 - the other callbacks must still run.
                get_logger("RPC_CHANNEL").error(
                    f"An RPC disconnect callback failed {describe_error(error)}"
                )

        await asyncio.gather(*(run(callback) for callback in self._disconnect_handlers))

    async def on_error(self, error: Exception) -> None:
        """Notify observers of an incoming RPC error."""
        await self.on_handler_event(self._error_handlers, self, error)

    async def on_request(self, message: RpcRequest) -> None:
        """Invoke an exposed method and send its validated return value to the peer."""
        name = message.method
        if name.startswith("_") and name not in EXPOSED_BUILT_IN_METHODS:
            return
        method = _find_method(self.methods, name)
        if method is None:
            raise UnknownMethodException("The requested RPC method is not available.")
        result = await method(**(message.arguments or {}))
        if result is NoResponse:
            return
        declared = _return_type_of(method)
        result_type = self.get_return_type(method)
        type_name = (
            UNKNOWN_TYPE
            if isinstance(declared.annotation, str)
            else getattr(result_type, "__name__", UNKNOWN_TYPE)
        )
        if result_type is not str:
            # A subclass can override get_return_type.
            adapter = declared.adapter if result_type is declared.hint else TypeAdapter(result_type)
            validated = adapter.validate_python(result)
        elif declared.annotation is Signature.empty:
            validated, type_name = _unannotated_result(message, result, declared)
        else:
            validated = str(result)
        response = RpcResponse(call_id=message.call_id, result=validated, result_type=type_name)
        await self.send(RpcMessage(response=response))

    def get_saved_promise(self, call_id: str) -> RpcPromise:
        """Get a pending request by its ID."""
        return self.requests[call_id]

    def get_saved_response(self, call_id: str) -> RpcResponse[Any]:
        """Get the received response without consuming it."""
        return self.responses[call_id]

    def clear_saved_call(self, call_id: str) -> None:
        """Forget a completed or cancelled call."""
        self.requests.pop(call_id, None)
        self.responses.pop(call_id, None)

    async def on_response(self, response: RpcResponse[Any]) -> None:
        """Wake the matching caller, discarding unsolicited and late replies."""
        if response.call_id in self.requests and response.call_id not in self.responses:
            self.responses[response.call_id] = response
            self.requests[response.call_id].set()

    def _limit(self, timeout: Timeout) -> float | None:
        return self.default_response_timeout if isinstance(timeout, type) else timeout

    async def wait_for_response(
        self, promise: RpcPromise, timeout: Timeout = DEFAULT_TIMEOUT
    ) -> RpcResponse[Any]:
        """Consume a pending response.

        Args:
            promise: Request handle returned by async_call.
            timeout: Seconds to wait, None for no deadline, or the channel default.

        Raises:
            TimeoutError: The deadline expired.
            RpcChannelClosedException: The channel closed before the reply.
        """
        try:
            async with asyncio.timeout(self._limit(timeout)):
                await promise.wait()
            if promise.call_id not in self.responses:
                # The transport knows the code before the channel is closed.
                code = self.socket.close_code if self.close_code is None else self.close_code
                raise RpcChannelClosedException(
                    f"The channel closed before the RPC response (code {code})."
                )
            return self.responses[promise.call_id]
        finally:
            self.clear_saved_call(promise.call_id)

    async def async_call(
        self, name: str, args: Mapping[str, object] | None = None, call_id: str | None = None
    ) -> RpcPromise:
        """Send a request, registering its promise before the peer can respond.

        The call stays saved until wait_for_response collects its reply. Pass the call_id of the
        promise to clear_saved_call if you do not collect it, or if the method never replies.
        """
        if self.isClosed() or self._stopped_reading:
            raise RpcChannelClosedException("Cannot send on a closed channel.")
        call_id = call_id or gen_uid()
        if call_id in self.requests:
            raise ValueError("An RPC request with this call ID is already pending.")
        request = RpcRequest(
            method=name, arguments=dict(args or {}), call_id=call_id, typed_results=True
        )
        promise = self.requests[call_id] = RpcPromise(request, self._expect_reply)
        try:
            # The peer may read this only after this side read more of its messages.
            with promise.expected():
                await self.send(RpcMessage(request=request))
        except BaseException:
            self.clear_saved_call(call_id)
            raise
        return promise

    async def call(
        self,
        name: str,
        args: Mapping[str, object] | None = None,
        timeout: Timeout = DEFAULT_TIMEOUT,
    ) -> RpcResponse[Any]:
        """Call a peer method and wait for the correlated response.

        Args:
            name: Method of the peer.
            args: Its keyword arguments.
            timeout: Seconds to wait, None for no deadline, or the channel default. They
                include the time until a peer that reads slowly takes the request.

        Raises:
            TimeoutError: The deadline expired. The peer may still run the method.
            RpcChannelClosedException: The channel closed before the reply.
        """
        async with asyncio.timeout(self._limit(timeout)):
            return await self.wait_for_response(await self.async_call(name, args), timeout=None)
