"""One side of a connection, on the released package or on this checkout.

Runs as a script in the environment of either one, so it uses only what both of them have.
"""

import argparse
import asyncio
import json
import os
import socket
from math import nan
from typing import TYPE_CHECKING, Any, Optional, cast

import uvicorn
from fastapi import FastAPI
from pydantic import BaseModel
from tenacity import wait_fixed
from typing_extensions import override

import fastapi_websocket_rpc
from fastapi_websocket_rpc import (
    RpcMethodsBase,
    RpcUtilityMethods,
    WebSocketFrameType,
    WebSocketRpcClient,
    WebsocketRPCEndpoint,
)
from fastapi_websocket_rpc.rpc_methods import NoResponse
from fastapi_websocket_rpc.simplewebsocket import JsonSerializingWebSocket

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Coroutine, Sequence

    from fastapi_websocket_rpc import RpcChannel
    from fastapi_websocket_rpc.schemas import RpcMessage

REFUSAL = cast("type[Exception]", getattr(fastapi_websocket_rpc, "RpcRefusedError", RuntimeError))


def untyped(value: object) -> object:
    """Hide a value that contradicts its annotation from the type checker."""
    return value


class Item(BaseModel):
    name: str


class SpecialItem(Item):
    size: int = 5


class Opaque:
    @override
    def __str__(self) -> str:
        return "opaque"


class ResultMethods(RpcMethodsBase):
    """Return values under each kind of return annotation.

    This module evaluates its annotations, because postponed ones change the replies.
    """

    async def unannotated(self):  # noqa: ANN201 - the missing annotation is the case.
        return 3

    async def unannotated_none(self):  # noqa: ANN201 - the missing annotation is the case.
        return None

    async def unannotated_model(self):  # noqa: ANN201 - the missing annotation is the case.
        return Item(name="a")

    async def unannotated_text(self):  # noqa: ANN201 - the missing annotation is the case.
        return "None"

    async def unannotated_nested(self):  # noqa: ANN201 - the missing annotation is the case.
        return {"items": [Item(name="a")], "total": None}

    async def unannotated_nan(self):  # noqa: ANN201 - the missing annotation is the case.
        return [nan]

    async def unannotated_object(self):  # noqa: ANN201 - the missing annotation is the case.
        return Opaque()

    async def text(self) -> str:
        return "a"

    async def text_from_int(self) -> str:
        return cast("str", untyped(3))

    async def flag(self) -> bool:
        return True

    async def flag_from_text(self) -> bool:
        return cast("bool", untyped("yes"))

    async def nothing(self) -> None:
        return None

    async def model(self) -> Item:
        return Item(name="a")

    async def model_from_dict(self) -> Item:
        return cast("Item", untyped({"name": "a"}))

    async def model_subclass(self) -> Item:
        return SpecialItem(name="a")

    async def numbers(self) -> list[int]:
        return [1, 2]

    async def models(self) -> list[Item]:
        return [Item(name="a")]

    async def mapping(self) -> dict[str, int]:
        return {"a": 1}

    async def anything(self) -> Any:  # noqa: ANN401 - Any is the case.
        return Item(name="a")

    async def instance(self) -> object:
        return {"a": 1}

    async def optional_value(self) -> Optional[int]:  # noqa: UP045 - differs from int | None.
        return 4

    async def optional_none(self) -> int | None:
        return None

    async def quoted_text(self) -> "str":
        return "a"

    async def quoted_flag(self) -> "bool":
        return True

    async def quoted_nothing(self) -> "None":
        return None

    async def quoted_numbers(self) -> "list[int]":
        return [1, 2]

    async def invalid(self) -> int:
        return cast("int", untyped("a"))


class NewlyAnsweredMethods(RpcMethodsBase):
    """Quoted annotations that the released package cannot answer."""

    async def quoted_text_from_int(self) -> "str":
        return cast("str", untyped(3))

    async def quoted_model(self) -> "Item":
        return Item(name="a")

    async def quoted_anything(self) -> "Any":  # noqa: ANN401 - Any is the case.
        return {"a": 1}

    async def type_checking_only(self) -> "Sequence[int]":
        return [1, 2]


class PeerMethods(ResultMethods, RpcUtilityMethods):
    """Methods of both sides. The started calls leave the released reader free to read replies."""

    def __init__(self) -> None:
        super().__init__()
        self.pings = 0
        self.recorded: list[int] = []
        self.saved: Any = None
        self.peer_id = ""
        self.tasks: set[asyncio.Task[None]] = set()

    @override
    async def _ping_(self) -> str:
        self.pings += 1
        return await super()._ping_()

    async def ping_count(self) -> int:
        return self.pings

    async def peer_channel_id(self) -> str:
        return self.peer_id

    async def record(self, number: int) -> int:
        await asyncio.sleep(0.001)
        self.recorded.append(number)
        return number

    async def ignore(self, text: str) -> type[NoResponse]:
        del text
        return NoResponse

    async def sleep(self, seconds: float) -> bool:
        await asyncio.sleep(seconds)
        return True

    async def recorded_numbers(self) -> list[int]:
        return self.recorded

    async def relay(self, text: str) -> str:
        return str((await self.channel.other.echo(text=text)).result)

    async def start_call(self, method: str, arguments: dict[str, Any]) -> bool:
        async def call() -> None:
            self.saved = (await self.channel.call(method, arguments)).result

        return self._start(call())

    async def start_burst(self, count: int) -> bool:
        async def call() -> None:
            self.saved = await burst(self.channel, count)

        return self._start(call())

    async def start_unannotated_calls(self) -> bool:
        async def call() -> None:
            self.saved = await unannotated_replies(self.channel)

        return self._start(call())

    async def saved_result(self) -> Any:  # noqa: ANN401 - the result of any method.
        return self.saved

    async def refuse(self) -> bool:
        raise REFUSAL("not allowed")

    async def send_raw(self, text: str) -> bool:
        await transport_of(self.channel.socket).send(text)
        return True

    def _start(self, call: "Coroutine[Any, Any, None]") -> bool:
        task = asyncio.create_task(call)
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)
        return True


class BinarySerializingWebSocket(JsonSerializingWebSocket):
    @override
    def _serialize(self, msg: "RpcMessage") -> bytes:
        return msg.model_dump_json().encode()


def transport_of(socket: object) -> Any:  # noqa: ANN401 - the releases have no common type.
    return cast("Any", socket)._websocket  # noqa: SLF001 - neither release has a public way.


async def burst(channel: "RpcChannel", count: int) -> list[int]:
    promises = [await channel.async_call("record", {"number": n}) for n in range(count)]
    return [(await channel.wait_for_response(promise)).result for promise in promises]


async def unannotated_replies(channel: "RpcChannel") -> dict[str, object]:
    names = [name for name in vars(ResultMethods) if name.startswith("unannotated")]
    replies = {name: await channel.call(name) for name in names}
    return {name: [reply.result, reply.result_type] for name, reply in replies.items()}


async def eventually(client: WebSocketRpcClient, method: str) -> Any:  # noqa: ANN401
    """Poll a method of the other side until it returns something."""
    while not (result := (await client.call(method)).result):  # noqa: ASYNC110 - a remote state.
        await asyncio.sleep(0.01)
    return result


async def error_of(call: "Awaitable[object]") -> str | None:
    try:
        await call
    except Exception as failure:  # noqa: BLE001 - the type is what the caller sees.
        return type(failure).__name__
    return None


async def end_of(client: WebSocketRpcClient, call: "Awaitable[object]") -> object:
    """Report how a call that ends the connection looks to the caller."""
    error = await error_of(call)
    await client.channel.wait_until_closed()
    connection = transport_of(transport_of(client.ws))
    await connection.wait_closed()
    # The released channel does not know the code.
    known = client.channel if hasattr(client.channel, "close_code") else connection
    return [error, cast("Any", known).close_code, cast("Any", known).close_reason]


async def calls(client: WebSocketRpcClient) -> object:
    text = "こんにちは"
    echo = await client.other.echo(text=text)
    model = await client.other.model()
    await client.other.start_call(method="echo", arguments={"text": text})
    return [
        [echo.result, echo.result_type],
        [model.result, model.result_type],
        await eventually(client, "saved_result"),
    ]


async def unannotated(client: WebSocketRpcClient) -> object:
    replies = await unannotated_replies(client.channel)
    await client.other.start_unannotated_calls()
    return [replies, await eventually(client, "saved_result")]


async def callbacks(client: WebSocketRpcClient) -> object:
    callback = await client.other.call_me_back(method_name="echo", args={"text": "back"})
    # The reply to the callback is on its way before the answer to a call made after it.
    await client.other.start_call(method="echo", arguments={"text": "sync"})
    await eventually(client, "saved_result")
    return (await client.other.get_response(call_id=callback.result)).result["result"]


async def nested_on_server(client: WebSocketRpcClient) -> object:
    return (await client.other.relay(text="nested")).result


async def nested_on_client(client: WebSocketRpcClient) -> object:
    await client.other.start_call(method="relay", arguments={"text": "nested"})
    return await eventually(client, "saved_result")


async def keep_alive(client: WebSocketRpcClient) -> object:
    while (await client.other.ping_count()).result < 5:  # noqa: ASYNC110 - a remote state.
        await asyncio.sleep(0.05)
    return client.channel.isClosed()


async def slow_on_connect(client: WebSocketRpcClient) -> object:
    methods = cast("PeerMethods", client.channel.methods)
    return [methods.saved, (await client.other.echo(text="connected")).result]


async def keep_alive_during_slow_on_connect(client: WebSocketRpcClient) -> object:
    await asyncio.sleep(0.6)
    closed = client.channel.isClosed()
    return [closed, (await client.call("echo", {"text": "ready"}, timeout=None)).result]


async def keep_alive_during_slow_method(client: WebSocketRpcClient) -> object:
    slow = asyncio.create_task(client.call("sleep", {"seconds": 0.8}, timeout=None))
    # More than the socket buffers take, for a server that does not read meanwhile.
    text = os.urandom(450_000).hex()
    for _ in range(20):
        await client.channel.async_call("ignore", {"text": text})
    return [(await slow).result, (await client.other.echo(text="still open")).result]


async def channel_ids(client: WebSocketRpcClient) -> object:
    own = await eventually(client, "peer_channel_id")
    other = (await client.call("_get_channel_id_")).result
    return [own == client.channel.id, isinstance(other, str) and other != own]


async def client_burst(client: WebSocketRpcClient) -> object:
    replies = await burst(client.channel, 500)
    return [replies, (await client.other.recorded_numbers()).result]


async def server_burst(client: WebSocketRpcClient) -> object:
    await client.other.start_burst(count=500)
    methods = cast("PeerMethods", client.channel.methods)
    return [await eventually(client, "saved_result"), methods.recorded]


async def big_messages(client: WebSocketRpcClient) -> object:
    text = "x" * 1_000_000
    await client.other.start_call(method="echo", arguments={"text": text})
    return [
        (await client.other.echo(text=text)).result == text,
        await eventually(client, "saved_result") == text,
    ]


async def too_big_reply(client: WebSocketRpcClient) -> object:
    return await end_of(client, client.other.echo(text="x" * 2_000_000))


async def refused(client: WebSocketRpcClient) -> object:
    return await end_of(client, client.other.refuse())


async def unknown_method(client: WebSocketRpcClient) -> object:
    return await end_of(client, client.other.missing())


async def contradicting_result(client: WebSocketRpcClient) -> object:
    error = await error_of(client.call("invalid", timeout=0.5))
    return [error, (await client.other.echo(text="still open")).result]


async def refused_without_close(client: WebSocketRpcClient) -> object:
    """The released server stops reading after an error of a method, and closes nothing."""
    return [await error_of(client.call("refuse", timeout=0.5)), client.channel.isClosed()]


async def server_sends_unknown_fields(client: WebSocketRpcClient) -> object:
    request = {"method": "record", "arguments": {"number": 7}, "call_id": "x", "later": 1}
    for message in ({"later": 1}, {"request": request, "later": 1}):
        await client.other.send_raw(text=json.dumps(message))
    await client.other.start_call(method="echo", arguments={"text": "still open"})
    methods = cast("PeerMethods", client.channel.methods)
    return [await eventually(client, "saved_result"), methods.recorded]


async def server_sends_invalid_json(client: WebSocketRpcClient) -> object:
    return await end_of(client, client.other.send_raw(text="{"))


async def server_sends_no_rpc_message(client: WebSocketRpcClient) -> object:
    return await end_of(client, client.other.send_raw(text='{"request": {"method": 1}}'))


SCENARIOS: "dict[str, Callable[[WebSocketRpcClient], Awaitable[object]]]" = {
    scenario.__name__: scenario
    for scenario in (
        calls,
        unannotated,
        callbacks,
        nested_on_server,
        nested_on_client,
        keep_alive,
        slow_on_connect,
        keep_alive_during_slow_on_connect,
        keep_alive_during_slow_method,
        channel_ids,
        client_burst,
        server_burst,
        big_messages,
        too_big_reply,
        refused,
        unknown_method,
        contradicting_result,
        refused_without_close,
        server_sends_unknown_fields,
        server_sends_invalid_json,
        server_sends_no_rpc_message,
    )
}


async def run_client(options: argparse.Namespace) -> object:
    settings: dict[str, Any] = {
        "serializing_socket_cls": SOCKETS[options.frames],
        "websocket_client_handler_cls": getattr(fastapi_websocket_rpc, options.transport),
    }
    if options.frame_type is not None:
        settings["frame_type"] = WebSocketFrameType(options.frame_type)
    if options.scenario == "reconnect":
        for _ in range(2):
            async with WebSocketRpcClient(
                options.uri, retry_config={"wait": wait_fixed(0.05)}, **settings
            ) as client:
                await client.other.echo(text="connected")
                print("connected", flush=True)
                await client.channel.wait_until_closed()
        return "reconnected"
    if "slow_on_connect" in options.scenario:
        WebSocketRpcClient.WAIT_FOR_INITIAL_CONNECTION = 0.05
    if options.scenario == "slow_on_connect":
        settings["on_connect"] = [save_echo]
    if options.scenario.startswith("keep_alive"):
        settings["keep_alive"] = 0.02
    if options.scenario.startswith("keep_alive_during"):
        settings["default_response_timeout"] = 0.1
    async with WebSocketRpcClient(
        options.uri,
        PeerMethods(),
        retry_config=False,
        **settings,
    ) as client:
        return await SCENARIOS[options.scenario](client)


async def save_echo(channel: "RpcChannel") -> None:
    reply = await channel.other.echo(text="from on_connect")
    cast("PeerMethods", channel.methods).saved = reply.result


async def save_peer_id(channel: "RpcChannel") -> None:
    methods = cast("PeerMethods", channel.methods)

    async def save() -> None:
        methods.peer_id = await channel.get_other_channel_id()

    methods._start(save())  # noqa: SLF001 - a public method would be exposed to the peer.


def run_server(options: argparse.Namespace) -> None:
    async def wait(_channel: "RpcChannel") -> None:
        await asyncio.sleep(options.connect_seconds)

    app = FastAPI()
    WebsocketRPCEndpoint(
        PeerMethods(),
        on_connect=[save_peer_id, wait],
        frame_type=WebSocketFrameType(options.frame_type or options.frames),
        serializing_socket_cls=SOCKETS[options.frames],
        rpc_channel_get_remote_id=True,
    ).register_route(app)
    listener = socket.create_server(("127.0.0.1", options.port))
    print(listener.getsockname()[1], flush=True)
    config = uvicorn.Config(app, ws=options.ws, log_level="warning", lifespan="off")
    uvicorn.Server(config).run(sockets=[listener])


SOCKETS = {"text": JsonSerializingWebSocket, "binary": BinarySerializingWebSocket}


def main() -> None:
    parser = argparse.ArgumentParser()
    commands = parser.add_subparsers(dest="command", required=True)
    server = commands.add_parser("server")
    server.add_argument("--port", type=int, default=0)
    server.add_argument("--ws", default="auto")
    server.add_argument("--connect-seconds", type=float, default=0)
    client = commands.add_parser("client")
    client.add_argument("scenario", choices=[*SCENARIOS, "reconnect"])
    client.add_argument("uri")
    client.add_argument("--transport", default="WebSocketsClientHandler")
    for command in (server, client):
        # What the serializer returns, and what the frame_type option says.
        command.add_argument("--frames", choices=SOCKETS, default="text")
        command.add_argument("--frame-type", choices=list(WebSocketFrameType))
    options = parser.parse_args()
    if options.command == "server":
        run_server(options)
    else:
        print(json.dumps(asyncio.run(run_client(options))), flush=True)


if __name__ == "__main__":
    main()
