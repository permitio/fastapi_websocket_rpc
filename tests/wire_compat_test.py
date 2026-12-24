"""The released package talks to this checkout, in its own environment and over a real socket."""

from __future__ import annotations

import json
import re
import subprocess
import sys
from contextlib import contextmanager
from pathlib import Path
from threading import Thread
from typing import TYPE_CHECKING

import pytest
from websockets.sync.client import connect
from websockets.sync.server import serve

from tests.result_type_test import RELEASED_REPLIES

if TYPE_CHECKING:
    from collections.abc import Generator

    from websockets.sync.server import ServerConnection

RELEASED = "fastapi-websocket-rpc[websocket-client]==0.1.29"
# Dependencies of the time when the package was released, as its installations have them.
# Pydantic has wheels for Python 3.14 since October 2025.
RELEASED_BEFORE = "2025-05-15" if sys.version_info < (3, 14) else "2025-11-15"
PEER = Path(__file__).with_name("wire_peer.py")

pytestmark = [pytest.mark.wire_compat, pytest.mark.timeout(120)]


@pytest.fixture(scope="session")
def released_python(tmp_path_factory: pytest.TempPathFactory) -> str:
    environment = tmp_path_factory.mktemp("released")
    python = environment / "bin" / "python"
    uv = ["uv", "--no-config", "--quiet"]
    subprocess.run([*uv, "venv", "--python", sys.executable, environment], check=True)
    packages = [RELEASED, "uvicorn", "wsproto", "--exclude-newer", RELEASED_BEFORE]
    subprocess.run([*uv, "pip", "install", "--python", python, *packages], check=True)
    return str(python)


@pytest.fixture(params=["released server", "released client"])
def pythons(request: pytest.FixtureRequest, released_python: str) -> tuple[str, str]:
    """Interpreters of the server and of the client."""
    if request.param == "released server":
        return released_python, sys.executable
    return sys.executable, released_python


def command(python: str, *arguments: str) -> list[str]:
    # -P keeps this checkout out of the import path of the released package.
    return [python, "-P", str(PEER), *arguments]


@contextmanager
def running_server(python: str, *arguments: str) -> Generator[tuple[str, subprocess.Popen[str]]]:
    with subprocess.Popen(
        command(python, "server", *arguments), stdout=subprocess.PIPE, text=True
    ) as process:
        try:
            assert process.stdout is not None
            yield f"ws://127.0.0.1:{int(process.stdout.readline())}/ws", process
        finally:
            process.terminate()


def run_client(python: str, scenario: str, uri: str, *arguments: str) -> object:
    result = subprocess.run(
        command(python, "client", scenario, uri, *arguments),
        stdout=subprocess.PIPE,
        text=True,
        timeout=60,
        check=True,
    )
    return json.loads(result.stdout)


def exchange(pythons: tuple[str, str], scenario: str, *arguments: str) -> object:
    server, client = pythons
    with running_server(server) as (uri, _):
        return run_client(client, scenario, uri, *arguments)


CALLS = [["こんにちは", "str"], [{"name": "a"}, "Item"], "こんにちは"]


@pytest.mark.parametrize(
    "transport", ["WebSocketsClientHandler", "ProxyEnabledWebSocketClientHandler"]
)
def test_calls_both_ways(pythons: tuple[str, str], transport: str) -> None:
    assert exchange(pythons, "calls", "--transport", transport) == CALLS


def test_binary_frames(pythons: tuple[str, str]) -> None:
    server, client = pythons
    with running_server(server, "--frames", "binary") as (uri, _):
        assert run_client(client, "calls", uri, "--frames", "binary") == CALLS


def test_released_peer_gets_text_without_an_annotation(pythons: tuple[str, str]) -> None:
    replies = {
        "unannotated": ["3", "str"],
        "unannotated_none": ["None", "str"],
        "unannotated_model": ["name='a'", "str"],
        "unannotated_text": ["None", "str"],
        "unannotated_nested": ["{'items': [Item(name='a')], 'total': None}", "str"],
        "unannotated_nan": ["[nan]", "str"],
        "unannotated_object": ["opaque", "str"],
    }
    assert exchange(pythons, "unannotated") == [replies, replies]


@pytest.mark.parametrize("frames", ["text", "binary"])
def test_new_peers_exchange_values_without_an_annotation(frames: str) -> None:
    replies = {
        "unannotated": [3, "Any"],
        "unannotated_none": [None, "Any"],
        "unannotated_model": [{"name": "a"}, "Any"],
        "unannotated_text": ["None", "Any"],
        "unannotated_nested": [{"items": [{"name": "a"}], "total": None}, "Any"],
        "unannotated_nan": ["[nan]", "str"],
        "unannotated_object": ["opaque", "str"],
    }
    with running_server(sys.executable, "--frames", frames) as (uri, _):
        end = run_client(sys.executable, "unannotated", uri, "--frames", frames)
    assert end == [replies, replies]


WEBSOCKET_CLIENT = ("--transport", "ProxyEnabledWebSocketClientHandler")


def test_websocket_client_sends_bytes_to_a_text_endpoint(pythons: tuple[str, str]) -> None:
    assert exchange(pythons, "calls", "--frames", "binary", *WEBSOCKET_CLIENT) == CALLS


def test_websocket_client_calls_a_released_binary_endpoint(released_python: str) -> None:
    """The released client cannot, because it sends only text frames."""
    with running_server(released_python, "--frames", "binary") as (uri, _):
        frames = ("--frames", "binary", "--frame-type", "binary")
        assert run_client(sys.executable, "calls", uri, *frames, *WEBSOCKET_CLIENT) == CALLS


@pytest.mark.parametrize(
    ("scenario", "expected"),
    [
        ("callbacks", "back"),
        ("keep_alive", False),
        ("keep_alive_during_slow_method", [True, "still open"]),
        ("channel_ids", [True, True]),
        ("client_burst", [list(range(500))] * 2),
        ("server_burst", [list(range(500))] * 2),
        ("big_messages", [True, True]),
        ("server_sends_unknown_fields", ["still open", [7]]),
    ],
)
def test_scenario(pythons: tuple[str, str], scenario: str, expected: object) -> None:
    assert exchange(pythons, scenario) == expected


@pytest.mark.parametrize(
    "transport", ["WebSocketsClientHandler", "ProxyEnabledWebSocketClientHandler"]
)
def test_released_server_that_does_not_read_during_a_method(
    released_python: str, transport: str
) -> None:
    """With wsproto uvicorn stops reading while a message waits for the released server."""
    with running_server(released_python, "--ws", "wsproto") as (uri, _):
        scenario = "keep_alive_during_slow_method"
        end = run_client(sys.executable, scenario, uri, "--transport", transport)
        assert end == [True, "still open"]


def test_slow_on_connect(pythons: tuple[str, str]) -> None:
    server, client = pythons
    with running_server(server, "--connect-seconds", "1") as (uri, _):
        assert run_client(client, "slow_on_connect", uri) == ["from on_connect", "connected"]
        end = run_client(client, "keep_alive_during_slow_on_connect", uri)
        assert end == [False, "ready"]


def test_nested_calls(released_python: str) -> None:
    """The side that nests is this checkout, because the released one cannot."""
    assert exchange((sys.executable, released_python), "nested_on_server") == "nested"
    assert exchange((released_python, sys.executable), "nested_on_client") == "nested"


CLOSED = "RpcChannelClosedException"


@pytest.mark.parametrize(
    ("scenario", "expected"),
    [
        ("refused", [CLOSED, 1008, "not allowed"]),
        ("unknown_method", [CLOSED, 1008, "The requested RPC method is not available."]),
    ],
)
def test_released_client_sees_why_it_is_closed(
    released_python: str, scenario: str, expected: list[object]
) -> None:
    assert exchange((sys.executable, released_python), scenario) == expected


@pytest.mark.parametrize(
    ("scenario", "code"),
    [
        ("too_big_reply", 1009),
        ("server_sends_invalid_json", 1008),
        ("server_sends_no_rpc_message", 1008),
    ],
)
def test_client_closes_after_a_bad_message_of_a_released_server(
    released_python: str, scenario: str, code: int
) -> None:
    end = exchange((released_python, sys.executable), scenario)
    assert isinstance(end, list)
    assert end[1] == code


def test_result_that_contradicts_its_annotation_keeps_the_connection(released_python: str) -> None:
    end = exchange((released_python, sys.executable), "contradicting_result")
    assert end == ["TimeoutError", "still open"]
    # The released client raises the same error for a timeout as for a closed connection.
    end = exchange((sys.executable, released_python), "contradicting_result")
    assert end == [CLOSED, "still open"]


def test_timeout_ends_a_call_that_a_released_server_drops(released_python: str) -> None:
    end = exchange((released_python, sys.executable), "refused_without_close")
    assert end == ["TimeoutError", False]


@pytest.mark.parametrize("stop", ["terminate", "kill"])
def test_client_reconnects_after_a_server_restart(pythons: tuple[str, str], stop: str) -> None:
    server, client = pythons
    with (
        running_server(server) as (uri, first),
        subprocess.Popen(
            command(client, "client", "reconnect", uri), stdout=subprocess.PIPE, text=True
        ) as process,
    ):
        assert process.stdout is not None
        assert process.stdout.readline() == "connected\n"
        getattr(first, stop)()
        first.wait(timeout=30)
        port = uri.split(":")[2].removesuffix("/ws")
        with running_server(server, "--port", port) as (_, second):
            assert process.stdout.readline() == "connected\n"
            getattr(second, stop)()
            assert json.loads(process.stdout.readline()) == "reconnected"
            assert process.wait(timeout=30) == 0


def without_ids(frame: str | bytes) -> str:
    return re.sub(r"[0-9a-f]{32}", "<id>", str(frame))


def without_mark(request: str) -> str:
    """Remove what tells a peer since 1.0 that it may answer with values."""
    mark = ',"typed_results":true'
    assert request.count(mark) == 1
    return request.replace(mark, "")


def reply_frames(uri: str, name: str) -> list[str]:
    """Send one request and return the frames up to the reply to a ping that follows it."""
    frames: list[str] = []
    with connect(uri, proxy=None) as connection:
        for method, call_id in ((name, "1"), ("_ping_", "ping")):
            request = {"method": method, "arguments": {}, "call_id": call_id}
            connection.send(json.dumps({"request": request, "response": None}))
        while '"call_id":"ping"' not in "".join(frames):
            frames.append(without_ids(connection.recv(timeout=10)))
    return frames


def test_replies_have_the_released_bytes(released_python: str) -> None:
    names = [*RELEASED_REPLIES, "_get_channel_id_"]
    with (
        running_server(released_python) as (released, _),
        running_server(sys.executable) as (current, _),
    ):
        for name in names:
            expected = reply_frames(released, name)
            assert len(expected) == 3
            [channel_id_request, *replies] = reply_frames(current, name)
            assert [without_mark(channel_id_request), *replies] == expected, name


def first_frame(python: str, serializer: str, frame_type: str) -> type:
    with (
        running_server(python, "--frames", serializer, "--frame-type", frame_type) as (uri, _),
        connect(uri, proxy=None) as connection,
    ):
        return type(connection.recv(timeout=10))


@pytest.mark.parametrize("frame_type", ["text", "binary"])
@pytest.mark.parametrize(("serializer", "expected"), [("text", str), ("binary", bytes)])
def test_endpoint_sends_the_released_kind_of_frame(
    released_python: str, serializer: str, expected: type, frame_type: str
) -> None:
    assert first_frame(released_python, serializer, frame_type) is expected
    assert first_frame(sys.executable, serializer, frame_type) is expected


def request_frames(python: str) -> list[str]:
    """Return what a client sends for a call with one argument."""
    frames: list[str] = []

    def answer(connection: ServerConnection) -> None:
        for message in connection:
            frames.append(without_ids(message))
            request = json.loads(message)["request"]
            result = "pong" if request["method"] == "_ping_" else "nested"
            response = {"result": result, "result_type": "str", "call_id": request["call_id"]}
            connection.send(json.dumps({"request": None, "response": response}))

    with serve(answer, "127.0.0.1", 0) as server:
        thread = Thread(target=server.serve_forever)
        thread.start()
        try:
            uri = f"ws://127.0.0.1:{server.socket.getsockname()[1]}/ws"
            assert run_client(python, "nested_on_server", uri) == "nested"
        finally:
            server.shutdown()
            thread.join()
    return frames


def test_requests_have_the_released_bytes_and_a_mark(released_python: str) -> None:
    released = request_frames(released_python)
    assert len(released) == 2
    assert [without_mark(frame) for frame in request_frames(sys.executable)] == released
