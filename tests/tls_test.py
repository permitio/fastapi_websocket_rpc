from __future__ import annotations

import asyncio
import shutil
import ssl
import subprocess
from contextlib import asynccontextmanager, suppress
from typing import TYPE_CHECKING, Any

import pytest
from websockets.asyncio.server import serve
from websockets.exceptions import ConnectionClosed

from fastapi_websocket_rpc import ProxyEnabledWebSocketClientHandler, WebSocketsClientHandler

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator
    from pathlib import Path

    from websockets.asyncio.server import ServerConnection

    Handler = type[WebSocketsClientHandler | ProxyEnabledWebSocketClientHandler]

both_handlers = pytest.mark.parametrize(
    "handler", [WebSocketsClientHandler, ProxyEnabledWebSocketClientHandler]
)


@pytest.fixture(scope="module")
def certificate(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """Return a file with a new key and its self-signed certificate for 127.0.0.1."""
    openssl = shutil.which("openssl")
    if openssl is None:
        pytest.skip("The TLS tests make their certificate with the openssl command.")
    path = tmp_path_factory.mktemp("tls") / "certificate.pem"
    key = path.with_name("key.pem")
    command = [openssl, "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1"]
    command += ["-subj", "/CN=test", "-addext", "subjectAltName=IP:127.0.0.1"]
    command += ["-keyout", str(key), "-out", str(path)]
    subprocess.run(command, check=True, capture_output=True)  # noqa: S603 - fixed arguments.
    path.write_text(path.read_text() + key.read_text())
    return path


def trust(handler: Handler, certificate: Path) -> dict[str, Any]:
    if handler is WebSocketsClientHandler:
        return {"ssl": ssl.create_default_context(cafile=certificate)}
    return {"sslopt": {"ca_certs": str(certificate)}}


@asynccontextmanager
async def echo_server(certificate: Path, codes: asyncio.Queue[int | None]) -> AsyncGenerator[str]:
    async def echo(ws: ServerConnection) -> None:
        with suppress(ConnectionClosed):
            async for message in ws:
                await ws.send(message)
        await ws.wait_closed()
        codes.put_nowait(ws.close_code)

    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(certificate)
    async with serve(echo, "127.0.0.1", 0, ssl=context, max_size=None) as server:
        yield f"wss://127.0.0.1:{next(iter(server.sockets)).getsockname()[1]}/ws"


@both_handlers
async def test_messages_and_close_frame_pass_through_tls(
    handler: Handler, certificate: Path
) -> None:
    codes: asyncio.Queue[int | None] = asyncio.Queue()
    transport = handler()
    async with echo_server(certificate, codes) as uri, asyncio.timeout(5):
        await transport.connect(uri, **trust(handler, certificate))
        # One TLS record holds 16 KiB.
        messages = ["hello", "x" * 2**19, b"\x00" * 2**19]
        reading = asyncio.create_task(transport.recv())
        for message in messages:
            await transport.send(message)
        assert [await reading, await transport.recv(), await transport.recv()] == messages
        reading = asyncio.create_task(transport.recv())
        await asyncio.sleep(0.05)
        await transport.close(4000, "bye")
        assert await reading is None
        assert await codes.get() == 4000


@both_handlers
async def test_peer_learns_over_tls_that_its_message_is_too_big(
    handler: Handler, certificate: Path
) -> None:
    codes: asyncio.Queue[int | None] = asyncio.Queue()
    transport = handler()
    async with echo_server(certificate, codes) as uri, asyncio.timeout(5):
        await transport.connect(uri, max_size=100, **trust(handler, certificate))
        await transport.send("x" * 2**22)
        assert await transport.recv() is None
        assert transport.close_code == 1009
        assert await codes.get() == 1009


@both_handlers
async def test_unknown_certificate_is_refused(handler: Handler, certificate: Path) -> None:
    async with echo_server(certificate, asyncio.Queue()) as uri, asyncio.timeout(5):
        with pytest.raises(ssl.SSLCertVerificationError):
            await handler().connect(uri)
