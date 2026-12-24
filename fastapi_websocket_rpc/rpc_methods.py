# Peers receive the names of these return types, so this module must not postpone annotations.
import copy
import os
import sys
from typing import TYPE_CHECKING, Any, Self

from pydantic import BaseModel, Field

if TYPE_CHECKING:
    from fastapi_websocket_rpc.rpc_channel import RpcChannel

PING_RESPONSE = "pong"
EXPOSED_BUILT_IN_METHODS = frozenset({"_ping_", "_get_channel_id_"})


class NoResponse:
    """Return this sentinel from an RPC method to suppress a reply."""


class RpcMethodsBase:
    """Base class for methods exposed on a per-connection copy of this object.

    The peer can call every public attribute that is a function or a method, also in a
    `functools.partial`, inherited or synchronous. A synchronous one runs before the call
    fails. Names that start with an underscore are private, except the built-in ping and
    channel ID. Arguments are not checked against the annotations of a method.

    The return annotation of a method decides its reply. Pydantic validates the returned
    value against it and `result_type` carries its name. With `-> str` the peer receives
    `str(value)`. Without an annotation it receives the value as with `-> Any`, but
    `str(value)` if it runs a version before 1.0, if JSON cannot carry the value, or if the
    value is an iterator. An iterator inside another value is consumed and sent. The value
    of a model or dataclass includes the fields that `str()` leaves out, such as those with
    `repr=False`. Annotate the method or return only what the peer may see. A string
    annotation, including every annotation under `from __future__ import annotations`,
    validates in the same way and is named `"unknown-type"`. One that cannot be resolved
    at run time sends the value unchanged. A value that does not match is logged and
    gets no reply. Return `NoResponse` to send no reply.
    """

    _channel: "RpcChannel | None" = None

    def _set_channel_(self, channel: "RpcChannel") -> None:
        self._channel = channel

    @property
    def channel(self) -> "RpcChannel":
        """Return the bound channel when invoked on a connection."""
        if self._channel is None:
            raise RuntimeError("RPC methods must be bound to a channel before calling peers.")
        return self._channel

    def _copy_(self) -> Self:
        """Copy the methods object for one channel, retaining shared application state."""
        return copy.copy(self)

    async def _ping_(self) -> str:
        return PING_RESPONSE

    async def _get_channel_id_(self) -> str:
        return self.channel.id


class ProcessDetails(BaseModel):
    """Process metadata for trusted diagnostic clients."""

    pid: int = Field(default_factory=os.getpid)
    cmd: list[str] = Field(default_factory=sys.argv.copy)
    workingdir: str = Field(default_factory=os.getcwd)


class RpcUtilityMethods(RpcMethodsBase):
    """Utility methods for trusted peers, including local process information."""

    async def get_process_details(self) -> ProcessDetails:
        """Return the current command line, working directory and process ID."""
        return ProcessDetails()

    async def call_me_back(
        self, method_name: str = "", args: dict[str, object] | None = None
    ) -> str:
        """Start a callback and return its ID without blocking the reader on its response."""
        promise = await self.channel.async_call(method_name, args=args)
        return promise.call_id

    async def get_response(self, call_id: str = "") -> Any:  # noqa: ANN401 - peers receive this name.
        """Collect a previously completed callback response by ID."""
        response = self.channel.get_saved_response(call_id)
        self.channel.clear_saved_call(call_id)
        return response

    async def echo(self, text: str) -> str:
        """Return the supplied text unchanged."""
        return text
