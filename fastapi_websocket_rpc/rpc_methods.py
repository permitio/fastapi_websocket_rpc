from __future__ import annotations

import copy
import os
import sys
from typing import TYPE_CHECKING, Self

from pydantic import BaseModel, Field

if TYPE_CHECKING:
    from fastapi_websocket_rpc.rpc_channel import RpcChannel

PING_RESPONSE = "pong"
EXPOSED_BUILT_IN_METHODS = frozenset({"_ping_", "_get_channel_id_"})


class NoResponse:
    """Return this sentinel from an RPC method to suppress a reply."""


class RpcMethodsBase:
    """Base class for methods exposed on a per-connection copy of this object."""

    _channel: RpcChannel | None = None

    def _set_channel_(self, channel: RpcChannel) -> None:
        self._channel = channel

    @property
    def channel(self) -> RpcChannel:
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

    async def get_response(self, call_id: str = "") -> object:
        """Collect a previously completed callback response by ID."""
        response = self.channel.get_saved_response(call_id)
        self.channel.clear_saved_call(call_id)
        return response

    async def echo(self, text: str) -> str:
        """Return the supplied text unchanged."""
        return text
