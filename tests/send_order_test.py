from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING

import pytest
from typing_extensions import override

from fastapi_websocket_rpc import RpcChannel, RpcChannelClosedException, RpcMethodsBase
from tests.channel_test import Socket

if TYPE_CHECKING:
    from fastapi_websocket_rpc.schemas import RpcMessage


class CongestedSocket(Socket):
    """Hold messages back until the peer reads, as uvicorn does when its buffer is full."""

    def __init__(self) -> None:
        super().__init__()
        self.writable = asyncio.Event()
        self.closed_with: list[int] = []

    @override
    async def send(self, msg: RpcMessage) -> None:
        await self.writable.wait()
        await super().send(msg)

    @override
    async def close(self, code: int = 1000, reason: str = "") -> None:
        self.closed_with.append(code)

    @property
    def sent_ids(self) -> list[str | None]:
        return [message.request.call_id for message in self.sent if message.request is not None]


async def test_messages_leave_in_the_order_their_sends_started() -> None:
    socket = CongestedSocket()
    channel = RpcChannel(RpcMethodsBase(), socket)
    sends = [asyncio.create_task(channel.async_call("notify", call_id=str(n))) for n in range(2)]
    await asyncio.sleep(0.01)
    # This task runs after the buffer drained, but before the two waiting tasks wake up.
    sends.append(asyncio.create_task(channel.async_call("notify", call_id="2")))
    socket.writable.set()
    await asyncio.wait_for(asyncio.gather(*sends), 3)
    assert socket.sent_ids == ["0", "1", "2"]


async def test_cancelled_send_lets_the_next_one_through() -> None:
    socket = CongestedSocket()
    channel = RpcChannel(RpcMethodsBase(), socket)
    sends = [asyncio.create_task(channel.async_call("notify", call_id=str(n))) for n in range(3)]
    await asyncio.sleep(0.01)
    sends[0].cancel()
    sends[1].cancel()
    await asyncio.wait(sends[:2], timeout=3)
    socket.writable.set()
    await asyncio.wait_for(sends[2], 3)
    assert socket.sent_ids == ["2"]
    assert list(channel.requests) == ["2"]


@pytest.mark.parametrize("peer_left", [True, False])
async def test_close_ends_every_waiting_send(*, peer_left: bool) -> None:
    socket = CongestedSocket()
    channel = RpcChannel(RpcMethodsBase(), socket)
    sends = [asyncio.create_task(channel.async_call("notify")) for _ in range(3)]
    await asyncio.sleep(0.01)
    await asyncio.wait_for(channel.on_disconnect() if peer_left else channel.close(1013), 3)
    outcome = await asyncio.wait_for(asyncio.gather(*sends, return_exceptions=True), 3)
    assert [type(error) for error in outcome] == [RpcChannelClosedException] * 3
    assert socket.closed_with == ([] if peer_left else [1013])
    assert socket.sent == []
    assert channel.requests == {}


async def test_timeout_of_a_call_covers_a_send_that_waits() -> None:
    socket = CongestedSocket()
    channel = RpcChannel(RpcMethodsBase(), socket, default_response_timeout=0.05)
    async with asyncio.timeout(3):
        with pytest.raises(TimeoutError):
            await channel.call("slow", timeout=0.05)
        with pytest.raises(TimeoutError):
            await channel.other.slow()
        assert channel.requests == {}
        socket.writable.set()
        await channel.async_call("notify", call_id="next")
    assert socket.sent_ids == ["next"]


async def test_timeout_of_the_transport_is_passed_on() -> None:
    class SlowSocket(Socket):
        @override
        async def send(self, msg: RpcMessage) -> None:
            raise TimeoutError("The transport is slow.")

    channel = RpcChannel(RpcMethodsBase(), SlowSocket())
    with pytest.raises(TimeoutError, match="transport is slow"):
        await channel.async_call("notify")
