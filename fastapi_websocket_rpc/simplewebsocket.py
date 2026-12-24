from __future__ import annotations

import json
from abc import ABC, abstractmethod
from typing import TYPE_CHECKING, Any, Generic, TypeVar

from typing_extensions import override

if TYPE_CHECKING:
    from fastapi_websocket_rpc.schemas import RpcMessage

Outgoing = TypeVar("Outgoing")
Incoming = TypeVar("Incoming")


class SimpleWebSocket(ABC, Generic[Outgoing, Incoming]):
    """Minimal socket interface used by the RPC channel and transports."""

    @property
    def close_code(self) -> int | None:
        """WebSocket status code the connection ended with, None while open or if unknown."""
        return None

    @property
    def close_reason(self) -> str | None:
        """Reason the connection ended with, None while open or if unknown."""
        return None

    @property
    def received_size(self) -> int:
        """Size of the last message that recv returned, 0 if unknown.

        The channel uses it to bound the memory of requests that wait for their turn.
        """
        return 0

    @abstractmethod
    async def connect(self, uri: str, **connect_kwargs: Any) -> None:
        """Open the transport with the supplied connection options."""

    @abstractmethod
    async def send(self, msg: Outgoing) -> None:
        """Send one message.

        Raises:
            RpcChannelClosedException: The connection is closed.
        """

    @abstractmethod
    async def recv(self) -> Incoming | None:
        """Receive one message or return None on disconnect.

        Raises:
            ValueError: The peer sent something that is no message. The channel refuses it.
        """

    @abstractmethod
    async def close(self, code: int = 1000, reason: str = "") -> None:
        """Close the transport with a WebSocket status code and a reason for the peer.

        Closing a transport that is closed already does nothing.
        """


Frame = str | bytes
Transport = SimpleWebSocket[Frame, Frame]


class JsonSerializingWebSocket(SimpleWebSocket["RpcMessage", object]):
    """Encode RPC envelopes as JSON and decode incoming frames."""

    def __init__(self, websocket: Transport) -> None:
        self._websocket = websocket
        self._received_size = 0

    @property
    @override
    def close_code(self) -> int | None:
        """Status code of the wrapped transport."""
        return self._websocket.close_code

    @property
    @override
    def close_reason(self) -> str | None:
        """Close reason of the wrapped transport."""
        return self._websocket.close_reason

    @property
    @override
    def received_size(self) -> int:
        """Length of the last encoded message."""
        return self._received_size

    @override
    async def connect(self, uri: str, **connect_kwargs: Any) -> None:
        """Forward connection options to the transport."""
        await self._websocket.connect(uri, **connect_kwargs)

    def _serialize(self, msg: RpcMessage) -> Frame:
        return msg.model_dump_json()

    def _deserialize(self, buffer: Frame) -> object:
        return json.loads(buffer)

    @override
    async def send(self, msg: RpcMessage) -> None:
        """Send one encoded message."""
        await self._websocket.send(self._serialize(msg))

    @override
    async def recv(self) -> object | None:
        """Decode the next frame, preserving transport disconnects."""
        msg = await self._websocket.recv()
        if msg is None:
            return None
        self._received_size = len(msg)
        try:
            decoded = self._deserialize(msg)
        except RecursionError as error:
            raise ValueError("The message is nested too deeply.") from error
        if decoded is None:
            raise ValueError("The message is null.")
        return decoded

    @override
    async def close(self, code: int = 1000, reason: str = "") -> None:
        """Close the wrapped transport."""
        await self._websocket.close(code, reason)
