from __future__ import annotations

import asyncio
import gc
import json
import tracemalloc
from typing import TYPE_CHECKING

import pytest
from fastapi import FastAPI
from typing_extensions import override

from fastapi_websocket_rpc import (
    RpcChannel,
    RpcChannelClosedException,
    RpcMethodsBase,
    RpcRefusedError,
    WebSocketRpcClient,
    WebsocketRPCEndpoint,
    rpc_channel,
)
from fastapi_websocket_rpc.rpc_methods import NoResponse
from fastapi_websocket_rpc.schemas import RpcResponse
from fastapi_websocket_rpc.simplewebsocket import Frame, JsonSerializingWebSocket, SimpleWebSocket
from tests.channel_test import Socket

if TYPE_CHECKING:
    from fastapi_websocket_rpc.schemas import RpcMessage
    from tests.conftest import Server

BURST = 5000


class Recorder(RpcMethodsBase):
    """Record requests in the order they run, slowly enough for a backlog to build up."""

    def __init__(self, *, nested: bool = False, seconds: float = 0) -> None:
        self.numbers: list[int] = []
        self.done = asyncio.Event()
        self.nested = nested
        self.seconds = seconds

    async def record(self, number: int, last: int) -> type[NoResponse]:
        if self.nested and number % 1000 == 0:
            assert (await self.channel.other.confirm(number=number)).result == str(number)
        await asyncio.sleep(0.1 if number == 0 else self.seconds)
        self.numbers.append(number)
        if number == last:
            self.done.set()
        return NoResponse

    async def confirm(self, number: int) -> str:
        return str(number)

    async def send_burst(self, count: int) -> None:
        for number in range(count):
            await self.channel.async_call("record", {"number": number, "last": count - 1})


@pytest.mark.parametrize("nested", [False, True])
@pytest.mark.parametrize("to_server", [True, False])
async def test_burst_runs_completely_and_in_order(
    run_server: Server, *, nested: bool, to_server: bool
) -> None:
    server, client_methods = Recorder(nested=nested), Recorder(nested=nested)
    app = FastAPI()
    WebsocketRPCEndpoint(server).register_route(app)
    async with (
        run_server(app) as uri,
        WebSocketRpcClient(uri, client_methods, retry_config=False) as client,
    ):
        if to_server:
            receiver = server
            for number in range(BURST):
                await client.channel.async_call("record", {"number": number, "last": BURST - 1})
        else:
            receiver = client_methods
            await client.other.send_burst(count=BURST)
        await asyncio.wait_for(receiver.done.wait(), 10)
        assert receiver.numbers == list(range(BURST))
        assert (await client.ping()).result == "pong"


async def test_long_backlog_answers_websocket_pings(run_server: Server) -> None:
    recorder = Recorder(seconds=0.002)
    app = FastAPI()
    WebsocketRPCEndpoint(recorder).register_route(app)
    async with (
        run_server(app, ws_ping_seconds=0.2) as uri,
        WebSocketRpcClient(uri, retry_config=False) as client,
    ):
        for number in range(250):
            await client.channel.async_call("record", {"number": number, "last": 249})
        await asyncio.wait_for(recorder.done.wait(), 10)
        assert not client.channel.isClosed()


class ScriptedSocket(Socket):
    """Deliver ready messages without ever suspending, as a full receive buffer does."""

    def __init__(self, count: int, size: int = 0) -> None:
        super().__init__()
        self.count = count
        self.padding = "x" * size
        self.delivered = 0
        self.closed = asyncio.Event()

    @override
    async def recv(self) -> object | None:
        if self.delivered == self.count or self.closed.is_set():
            await self.closed.wait()
            return None
        self.delivered += 1
        return {"request": {"method": "work", "call_id": self.padding}}

    @override
    async def close(self, code: int = 1000, reason: str = "") -> None:
        self.closed.set()


class Worker(RpcMethodsBase):
    def __init__(self, expected: int = 0) -> None:
        self.expected = expected
        self.finished: list[int] = []
        self.done = asyncio.Event()
        self.resume = asyncio.Event()
        self.ask_peer = asyncio.Event()

    async def work(self) -> type[NoResponse]:
        await self.resume.wait()
        if self.ask_peer.is_set():
            await self.channel.other.never_answered()
        self.finished.append(len(self.finished))
        if len(self.finished) == self.expected:
            self.done.set()
        return NoResponse


async def _settle() -> None:
    for _ in range(100):
        await asyncio.sleep(0)


async def test_reading_pauses_while_the_backlog_is_full(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(rpc_channel, "PAUSE_READING_BYTES", 100_000)
    methods, socket = Worker(expected=50), ScriptedSocket(count=50, size=10_000)
    channel = RpcChannel(methods, socket)
    serving = asyncio.create_task(channel.serve())
    await _settle()
    assert methods.finished == []
    assert 10 <= socket.delivered <= 12
    methods.resume.set()
    await asyncio.wait_for(methods.done.wait(), 3)
    assert socket.delivered == 50
    await channel.close()
    await asyncio.wait_for(serving, 3)


@pytest.mark.parametrize("answered", [True, False])
async def test_reading_pauses_until_something_waits_for_the_reply(
    monkeypatch: pytest.MonkeyPatch, *, answered: bool
) -> None:
    monkeypatch.setattr(rpc_channel, "PAUSE_READING_BYTES", 100_000)
    socket = ScriptedSocket(count=50, size=10_000)
    channel = RpcChannel(Worker(), socket)
    promise = await channel.async_call("anything", call_id="1")
    if answered:
        await channel.on_response(RpcResponse(result="", result_type="str", call_id="1"))
    serving = asyncio.create_task(channel.serve())
    await _settle()
    assert 10 <= socket.delivered <= 12
    waiting = asyncio.create_task(promise.wait())
    await _settle()
    assert waiting.done() == answered
    assert (socket.delivered == 50) == (not answered)
    await channel.close()
    await asyncio.wait_for(asyncio.gather(serving, waiting), 3)


async def test_reading_pauses_again_after_a_wait_ends(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(rpc_channel, "PAUSE_READING_BYTES", 100_000)
    socket = ScriptedSocket(count=50, size=10_000)
    channel = RpcChannel(Worker(), socket)
    promise = await channel.async_call("anything")
    waiting = asyncio.create_task(promise.wait())
    await asyncio.sleep(0)
    waiting.cancel()
    await asyncio.wait([waiting])
    serving = asyncio.create_task(channel.serve())
    await _settle()
    assert 10 <= socket.delivered <= 12
    await channel.close()
    await asyncio.wait_for(serving, 3)


async def test_reading_goes_on_while_a_call_waits_for_its_send(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class FullSocket(ScriptedSocket):
        @override
        async def send(self, msg: RpcMessage) -> None:
            await asyncio.Event().wait()

    monkeypatch.setattr(rpc_channel, "PAUSE_READING_BYTES", 100_000)
    methods, socket = Worker(), FullSocket(count=50, size=10_000)
    methods.ask_peer.set()
    methods.resume.set()
    channel = RpcChannel(methods, socket)
    serving = asyncio.create_task(channel.serve())
    await _settle()
    assert socket.delivered == 50
    await channel.close()
    await asyncio.wait_for(serving, 3)


async def test_close_ends_a_channel_that_paused_reading(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(rpc_channel, "PAUSE_READING_BYTES", 10_000)
    channel = RpcChannel(Worker(), ScriptedSocket(count=50, size=10_000))
    serving = asyncio.create_task(channel.serve())
    await _settle()
    await channel.close()
    await asyncio.wait_for(serving, 3)


async def test_reading_goes_on_up_to_the_limit_while_a_reply_is_missing(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(rpc_channel, "PAUSE_READING_BYTES", 50_000)
    monkeypatch.setattr(rpc_channel, "MAX_BACKLOG_BYTES", 500_000)
    methods, socket = Worker(), ScriptedSocket(count=1000, size=10_000)
    channel = RpcChannel(methods, socket)
    errors: list[Exception] = []

    async def on_error(channel: RpcChannel, error: Exception) -> None:
        errors.append(error)
        # No reply can arrive any more, so this must not wait for one.
        with pytest.raises(RpcChannelClosedException):
            await channel.other.explain()

    channel.register_error_handler([on_error])
    serving = asyncio.create_task(channel.serve())
    await _settle()
    assert socket.delivered < 10
    methods.ask_peer.set()
    methods.resume.set()
    with pytest.raises(RpcRefusedError, match="too many requests are waiting"):
        await asyncio.wait_for(serving, 3)
    assert 40 < socket.delivered < 60
    assert (channel.close_code, channel.close_reason) == (1008, "too many requests are waiting")
    assert [str(error) for error in errors] == ["too many requests are waiting"]
    assert len(caplog.records) == 1


async def test_error_callback_chooses_the_refusal_of_a_full_backlog(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(rpc_channel, "MAX_BACKLOG_BYTES", 50_000)

    async def on_error(_channel: RpcChannel, error: Exception) -> None:
        raise RpcRefusedError("slow down", 1013) from error

    channel = RpcChannel(Worker(), ScriptedSocket(count=1000, size=10_000))
    channel.register_error_handler([on_error])
    with pytest.raises(RpcRefusedError, match="slow down"):
        await asyncio.wait_for(channel.serve(), 3)
    assert (channel.close_code, channel.close_reason) == (1013, "slow down")


async def turns_of_other_tasks(monkeypatch: pytest.MonkeyPatch, seconds_per_request: float) -> int:
    """Run 1,000 requests that never suspend. Count how often another task ran meanwhile."""
    now = 0.0

    class Quick(Worker):
        @override
        async def work(self) -> type[NoResponse]:
            nonlocal now
            now += seconds_per_request
            return await super().work()

    monkeypatch.setattr(asyncio.get_running_loop(), "time", lambda: now)
    methods = Quick(expected=1000)
    methods.resume.set()
    channel = RpcChannel(methods, ScriptedSocket(count=1000))
    serving = asyncio.create_task(channel.serve())
    seen = set()
    while not methods.done.is_set():
        seen.add(len(methods.finished))
        await asyncio.sleep(0)
    await channel.close()
    await serving
    return len(seen)


async def test_backlog_leaves_time_for_other_tasks(monkeypatch: pytest.MonkeyPatch) -> None:
    assert await turns_of_other_tasks(monkeypatch, seconds_per_request=0.001) >= 1000


async def test_quick_requests_share_a_turn_of_the_event_loop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert 90 <= await turns_of_other_tasks(monkeypatch, seconds_per_request=0.0001) <= 110


class FrameTransport(SimpleWebSocket[Frame, Frame]):
    """Deliver encoded frames, then stay open until closed."""

    def __init__(self, frames: list[Frame]) -> None:
        self.frames = frames
        self.closed = asyncio.Event()

    @override
    async def connect(self, uri: str, **connect_kwargs: object) -> None:
        pass

    @override
    async def send(self, msg: Frame) -> None:
        pass

    @override
    async def recv(self) -> Frame | None:
        if not self.frames:
            await self.closed.wait()
            return None
        return self.frames.pop(0)

    @override
    async def close(self, code: int = 1000, reason: str = "") -> None:
        self.closed.set()


class Collector(RpcMethodsBase):
    """Keep the values that arrive once released."""

    def __init__(self) -> None:
        self.values: list[object] = []
        self.resume = asyncio.Event()

    async def collect(self, value: object) -> type[NoResponse]:
        await self.resume.wait()
        self.values.append(value)
        return NoResponse


def _collect(value: object) -> str:
    return json.dumps({"request": {"method": "collect", "arguments": {"value": value}}})


async def test_waiting_requests_take_about_the_memory_of_their_messages() -> None:
    nested: object = []
    for _ in range(50):
        nested = [nested]
    frames: list[Frame] = [_collect([nested] * 500) for _ in range(10)]
    size = sum(len(frame) for frame in frames)
    transport = FrameTransport(frames)
    channel = RpcChannel(Collector(), JsonSerializingWebSocket(transport))
    tracemalloc.start()
    try:
        # The first request runs, so it is decoded. The frames themselves are not counted.
        transport.frames.insert(0, _collect(None))
        serving = asyncio.create_task(channel.serve())
        await _settle()
        assert transport.frames == []
        gc.collect()
        assert tracemalloc.get_traced_memory()[0] < size
    finally:
        tracemalloc.stop()
    await channel.close()
    await asyncio.wait_for(serving, 3)


class Rewriting(JsonSerializingWebSocket):
    """Change what recv returns, as a socket that decrypts or checks messages does."""

    @override
    async def recv(self) -> object | None:
        message = await super().recv()
        if isinstance(message, dict):
            message["request"]["arguments"]["value"] += 100
        return message


class Counting(JsonSerializingWebSocket):
    """Decode with a state that a second decoding of the same frame would change."""

    decoded = 0

    @override
    def _deserialize(self, buffer: Frame) -> object:
        message = super()._deserialize(buffer)
        assert isinstance(message, dict)
        message["request"]["arguments"]["value"] += self.decoded * 100
        self.decoded += 1
        return message


@pytest.mark.parametrize(
    ("socket_class", "expected"),
    [
        (JsonSerializingWebSocket, [0, 1, 2, 3, 4]),
        (Rewriting, [100, 101, 102, 103, 104]),
        (Counting, [0, 101, 202, 303, 404]),
    ],
)
async def test_waiting_requests_keep_what_the_socket_decoded(
    socket_class: type[JsonSerializingWebSocket], expected: list[int]
) -> None:
    methods = Collector()
    transport = FrameTransport([_collect(number) for number in range(5)])
    channel = RpcChannel(methods, socket_class(transport))
    serving = asyncio.create_task(channel.serve())
    await _settle()
    assert transport.frames == []
    methods.resume.set()
    await _settle()
    assert methods.values == expected
    await channel.close()
    await asyncio.wait_for(serving, 3)


async def test_waiting_requests_keep_what_the_channel_received() -> None:
    class Channel(RpcChannel):
        @override
        async def receive(self) -> object | None:
            message = await super().receive()
            return message and {"request": {"method": "collect", "arguments": {"value": "checked"}}}

    methods = Collector()
    methods.resume.set()
    transport = FrameTransport([_collect("raw") for _ in range(3)])
    channel = Channel(methods, JsonSerializingWebSocket(transport))
    serving = asyncio.create_task(channel.serve())
    await _settle()
    assert methods.values == ["checked"] * 3
    await channel.close()
    await asyncio.wait_for(serving, 3)


async def test_decoded_messages_count_with_everything_they_hold(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(rpc_channel, "PAUSE_READING_BYTES", 100_000)

    class Custom(JsonSerializingWebSocket):
        """The channel cannot know how to decode a frame of this socket again."""

    # Each has about 200 bytes of text and 6 KB of lists.
    frames: list[Frame] = [_collect([[] for _ in range(100)]) for _ in range(100)]
    transport = FrameTransport(frames)
    channel = RpcChannel(Collector(), Custom(transport))
    serving = asyncio.create_task(channel.serve())
    await _settle()
    assert 80 < len(transport.frames) < 95
    await channel.close()
    await asyncio.wait_for(serving, 3)


async def test_reading_pauses_for_many_small_requests(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(rpc_channel, "PAUSE_READING_BYTES", 10 * 1024)
    socket = ScriptedSocket(count=1000, size=1)
    channel = RpcChannel(Worker(), socket)
    serving = asyncio.create_task(channel.serve())
    await _settle()
    assert socket.delivered < 20
    await channel.close()
    await asyncio.wait_for(serving, 3)


async def test_single_waiting_request_may_exceed_the_limit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(rpc_channel, "MAX_BACKLOG_BYTES", 5_000)
    methods = Worker(expected=2)
    # The first request runs at once, so only the second one waits.
    channel = RpcChannel(methods, ScriptedSocket(count=2, size=10_000))
    serving = asyncio.create_task(channel.serve())
    await _settle()
    methods.resume.set()
    await asyncio.wait_for(methods.done.wait(), 3)
    await channel.close()
    await asyncio.wait_for(serving, 3)


async def test_large_requests_of_a_quick_method_are_decoded_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    decoded = 0
    loads = json.loads

    def count(frame: Frame) -> object:
        nonlocal decoded
        decoded += 1
        return loads(frame)

    monkeypatch.setattr(json, "loads", count)
    methods = Collector()
    methods.resume.set()
    transport = FrameTransport([_collect("x" * 10_000) for _ in range(10)])
    channel = RpcChannel(methods, JsonSerializingWebSocket(transport))
    serving = asyncio.create_task(channel.serve())
    await _settle()
    assert len(methods.values) == 10
    assert decoded == 10
    await channel.close()
    await asyncio.wait_for(serving, 3)
