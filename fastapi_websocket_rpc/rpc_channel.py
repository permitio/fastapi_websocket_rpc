"""Bidirectional RPC request dispatch and response correlation."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Iterable
from inspect import Signature, getmembers, ismethod, signature
from typing import TYPE_CHECKING, Any, get_type_hints

from pydantic import TypeAdapter, ValidationError

from fastapi_websocket_rpc.logger import get_logger
from fastapi_websocket_rpc.rpc_methods import EXPOSED_BUILT_IN_METHODS, NoResponse
from fastapi_websocket_rpc.schemas import RpcMessage, RpcRequest, RpcResponse
from fastapi_websocket_rpc.utils import gen_uid

if TYPE_CHECKING:
    from fastapi_websocket_rpc.rpc_methods import RpcMethodsBase
    from fastapi_websocket_rpc.simplewebsocket import SimpleWebSocket


class DEFAULT_TIMEOUT:
    """Use the channel timeout, distinct from None, which disables deadlines."""


class RemoteValueError(ValueError):
    """A peer returned an invalid value."""


class RpcException(Exception):
    """An error occurred while handling an RPC."""


class RpcChannelClosedException(RpcException):
    """The channel closed before a response arrived."""


class UnknownMethodException(RpcException):
    """A requested method was not exposed."""


class RpcPromise:
    """Track completion of an outbound request."""

    def __init__(self, request: RpcRequest) -> None:
        if request.call_id is None:
            raise ValueError("An outgoing RPC request requires a call ID.")
        self.request = request
        self.call_id = request.call_id
        self._event = asyncio.Event()

    def set(self) -> None:
        """Signal that the channel has received a response."""
        self._event.set()

    async def wait(self) -> bool:
        """Wait for a response or channel closure."""
        return await self._event.wait()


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
        self._method_names = (
            {name for name, _ in getmembers(methods, ismethod)} if methods is not None else None
        )

    def __getattr__(self, name: str) -> RpcProxy:
        if name.startswith("_") and name not in EXPOSED_BUILT_IN_METHODS:
            raise AttributeError(name)
        if self._method_names is not None and name not in self._method_names:
            raise AttributeError(name)
        return RpcProxy(self._channel, name)


OnConnectCallback = Callable[["RpcChannel"], Awaitable[object]]
OnDisconnectCallback = Callable[["RpcChannel"], Awaitable[object]]
OnErrorCallback = Callable[["RpcChannel", Exception], Awaitable[object]]
Timeout = float | None | type[DEFAULT_TIMEOUT]


class RpcChannel:
    """Dispatch local methods and correlate responses for a single WebSocket connection."""

    def __init__(
        self,
        methods: RpcMethodsBase,
        socket: SimpleWebSocket[RpcMessage, object],
        channel_id: str | None = None,
        default_response_timeout: float | None = None,
        sync_channel_id: bool = False,
        **kwargs: object,
    ) -> None:
        self.methods = methods._copy_()
        self.methods._set_channel_(self)
        self.requests: dict[str, RpcPromise] = {}
        self.responses: dict[str, RpcResponse[Any]] = {}
        self.socket = socket
        self.default_response_timeout = default_response_timeout
        self.id = channel_id if channel_id is not None else gen_uid()
        self._sync_channel_id = sync_channel_id
        self._remote_id: asyncio.Task[str] | None = None
        self.other = RpcCaller(self)
        self._connect_handlers: list[OnConnectCallback] = []
        self._disconnect_handlers: list[OnDisconnectCallback] = []
        self._error_handlers: list[OnErrorCallback] = []
        self._closed = asyncio.Event()
        self._context = kwargs

    @property
    def context(self) -> dict[str, object]:
        """Access connection-specific values provided by the endpoint."""
        return self._context

    async def get_other_channel_id(self) -> str:
        """Return the peer's channel ID after connection with synchronization enabled."""
        if self._remote_id is None:
            raise RuntimeError("Connect with sync_channel_id=True to retrieve the peer ID.")
        return await asyncio.shield(self._remote_id)

    def get_return_type(self, method: Callable[..., object]) -> object:
        """Resolve the method's annotated return type, defaulting to text."""
        annotation = signature(method).return_annotation
        if annotation is Signature.empty:
            return str
        if not isinstance(annotation, str):
            return annotation
        try:
            return get_type_hints(method)["return"]
        except NameError:
            # TYPE_CHECKING-only imports can leave unrelated argument annotations unresolved.
            return Any

    async def send(self, data: RpcMessage) -> None:
        """Send an envelope to the peer."""
        await self.socket.send(data)

    async def receive(self) -> object | None:
        """Receive a decoded message from the transport."""
        return await self.socket.recv()

    async def close(self) -> None:
        """Close the transport and wake waiting callers."""
        if not self.isClosed():
            try:
                await self.socket.close()
            finally:
                await self.on_disconnect()

    def isClosed(self) -> bool:
        """Return whether this channel has disconnected."""
        return self._closed.is_set()

    async def wait_until_closed(self) -> bool:
        """Wait until the channel closes."""
        return await self._closed.wait()

    async def serve(self, *, connect: bool = False) -> None:
        """Read replies even while a local method awaits an RPC on the same socket.

        Keep requests ordered in one worker. Bound the backlog so an unresponsive
        handler cannot result in unbounded memory use or task creation.
        """
        requests: asyncio.Queue[RpcRequest] = asyncio.Queue(maxsize=16)

        async def dispatch_requests() -> None:
            if connect:
                await self.on_connect()
            while True:
                await self._dispatch(await requests.get())

        async with asyncio.TaskGroup() as tasks:
            worker = tasks.create_task(dispatch_requests())
            try:
                while (data := await self.receive()) is not None:
                    await self._process_message(data, requests)
            finally:
                worker.cancel()

    async def on_message(self, data: object) -> None:
        """Dispatch a decoded RPC envelope and notify handlers of processing errors."""
        await self._process_message(data, None)

    async def _process_message(
        self, data: object, requests: asyncio.Queue[RpcRequest] | None
    ) -> None:
        try:
            message = RpcMessage.model_validate(data)
        except ValidationError as error:
            get_logger("RPC_CHANNEL").warning("RPC validation failed")
            await self.on_error(error)
            return
        if message.response is not None:
            await self.on_response(message.response)
        if message.request is not None:
            if requests is None:
                await self._dispatch(message.request)
            else:
                requests.put_nowait(message.request)

    async def _dispatch(self, message: RpcRequest) -> None:
        try:
            await self.on_request(message)
        except ValidationError as error:
            get_logger("RPC_CHANNEL").warning("RPC result validation failed")
            await self.on_error(error)
        except Exception as error:
            await self.on_error(error)
            raise

    def register_connect_handler(self, coros: Iterable[OnConnectCallback] | None = None) -> None:
        """Register callbacks for a new connection."""
        if coros is not None:
            self._connect_handlers.extend(coros)

    def register_disconnect_handler(
        self, coros: Iterable[OnDisconnectCallback] | None = None
    ) -> None:
        """Register callbacks for channel closure."""
        if coros is not None:
            self._disconnect_handlers.extend(coros)

    def register_error_handler(self, coros: Iterable[OnErrorCallback] | None = None) -> None:
        """Register callbacks for errors while processing a message."""
        if coros is not None:
            self._error_handlers.extend(coros)

    async def on_handler_event(
        self, handlers: Iterable[Callable[..., Awaitable[object]]], *args: object, **kwargs: object
    ) -> None:
        """Run registered async handlers concurrently."""
        await asyncio.gather(*(callback(*args, **kwargs) for callback in handlers))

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
        """Release waiting callers and notify handlers once per connection."""
        if self.isClosed():
            return
        self._closed.set()
        for promise in self.requests.values():
            promise.set()
        if self._remote_id is not None:
            self._remote_id.cancel()
            await asyncio.gather(self._remote_id, return_exceptions=True)
        await self.on_handler_event(self._disconnect_handlers, self)

    async def on_error(self, error: Exception) -> None:
        """Notify observers of an incoming RPC error."""
        await self.on_handler_event(self._error_handlers, self, error)

    async def on_request(self, message: RpcRequest) -> None:
        """Invoke an exposed method and send its validated return value to the peer."""
        name = message.method
        if name.startswith("_") and name not in EXPOSED_BUILT_IN_METHODS:
            return
        method = getattr(self.methods, name, None)
        if not callable(method):
            raise UnknownMethodException("The requested RPC method is not available.")
        result = await method(**(message.arguments or {}))
        if result is NoResponse:
            return
        result_type = self.get_return_type(method)
        validated = (
            str(result) if result_type is str else TypeAdapter(result_type).validate_python(result)
        )
        response = RpcResponse(
            call_id=message.call_id,
            result=validated,
            result_type=getattr(result_type, "__name__", "unknown-type"),
        )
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
        limit = self.default_response_timeout if isinstance(timeout, type) else timeout
        try:
            async with asyncio.timeout(limit):
                await promise.wait()
            if promise.call_id not in self.responses:
                raise RpcChannelClosedException("The channel closed before the RPC response.")
            return self.responses[promise.call_id]
        finally:
            self.clear_saved_call(promise.call_id)

    async def async_call(
        self, name: str, args: dict[str, object] | None = None, call_id: str | None = None
    ) -> RpcPromise:
        """Send a request, registering its promise before the peer can respond."""
        if self.isClosed():
            raise RpcChannelClosedException("Cannot send on a closed channel.")
        call_id = call_id or gen_uid()
        if call_id in self.requests:
            raise ValueError("An RPC request with this call ID is already pending.")
        request = RpcRequest(method=name, arguments=args or {}, call_id=call_id)
        promise = self.requests[call_id] = RpcPromise(request)
        try:
            await self.send(RpcMessage(request=request))
        except BaseException:
            self.clear_saved_call(call_id)
            raise
        return promise

    async def call(
        self, name: str, args: dict[str, object] | None = None, timeout: Timeout = DEFAULT_TIMEOUT
    ) -> RpcResponse[Any]:
        """Call a peer method and wait for the correlated response."""
        return await self.wait_for_response(await self.async_call(name, args), timeout=timeout)
