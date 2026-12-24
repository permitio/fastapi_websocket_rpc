from enum import StrEnum
from typing import Any, Generic, TypeVar

from pydantic import BaseModel, Field

UUID = str
ResponseT = TypeVar("ResponseT")


class RpcRequest(BaseModel):
    """Named RPC call and its optional correlation ID.

    Attributes:
        typed_results: The caller accepts the value of a method without a return annotation.
            Versions before 1.0 neither send nor read this, and get the value as text.
    """

    method: str
    arguments: dict[str, Any] | None = Field(default_factory=dict)
    call_id: UUID | None = None
    # A request that does not set it keeps the bytes of released versions.
    typed_results: bool = Field(default=False, exclude_if=lambda accepted: not accepted)


class RpcResponse(BaseModel, Generic[ResponseT]):
    """Result and declared return type of a remote call."""

    result: ResponseT
    result_type: str | None
    call_id: UUID | None = None


class RpcMessage(BaseModel):
    """Wire envelope for requests and responses."""

    request: RpcRequest | None = None
    response: RpcResponse[Any] | None = None


class WebSocketFrameType(StrEnum):
    """Frame format expected by the FastAPI transport."""

    Text = "text"
    Binary = "binary"
