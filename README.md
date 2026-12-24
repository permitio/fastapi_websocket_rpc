# FastAPI WebSocket RPC

Call an async Python method on the other end of a WebSocket and await its result.
One connection works in both directions. For example, a client can submit a job and
the FastAPI server can call back with progress updates while the job runs.

[PyPI][pypi] · [Examples][examples] · [Contributing][contributing] · [Security][security]

## Install

In a Python project, install the package and an ASGI server for the example.

```sh
uv add fastapi-websocket-rpc uvicorn
```

Version 1.0.0 requires Python 3.11 or later and Pydantic 2. It is tested on Python 3.11
to 3.15. To update from 0.1.x, read the [upgrade notes][migration]. The public API is every
name that `fastapi_websocket_rpc` itself exports, plus the names in this README and in the
upgrade notes.

## Make a call

Save the server as `server.py`. Subclass `RpcMethodsBase` and define an async method
for each operation you want the client to call.

```python
from fastapi import FastAPI
from fastapi_websocket_rpc import RpcMethodsBase, WebsocketRPCEndpoint


class Greeter(RpcMethodsBase):
    async def greet(self, name: str) -> str:
        return f"Hello, {name}!"


app = FastAPI()
endpoint = WebsocketRPCEndpoint(Greeter())
endpoint.register_route(app, "/ws")
```

Start the server on loopback. This example accepts local connections without authentication.

```sh
uv run uvicorn server:app --host 127.0.0.1 --port 9000
```

Save the client as `client.py`. Pass arguments by name. The response carries the
remote method's return value in `result`.

```python
import asyncio

from fastapi_websocket_rpc import RpcMethodsBase, WebSocketRpcClient


async def main() -> None:
    async with WebSocketRpcClient(
        "ws://127.0.0.1:9000/ws",
        RpcMethodsBase(),
        default_response_timeout=5,
    ) as client:
        response = await client.other.greet(name="Ada")
        print(response.result)


asyncio.run(main())
```

In a second terminal, run `uv run python client.py`. It prints `Hello, Ada!` and
closes the connection. Stop the server with Ctrl+C.

## Annotate what a method returns

The return annotation of a method decides what the caller receives.

| Annotation | `result` | `result_type` |
| --- | --- | --- |
| none | the value as it is, or `str(value)` for a caller before 1.0 | `"Any"`, or `"str"` for text |
| `-> str` | `str(value)` | `"str"` |
| `-> bool`, `-> int`, `-> dict[str, int]` | the validated value | `"bool"`, `"int"`, `"dict"` |
| `-> None` | `null` | `"unknown-type"` |
| `-> Model` (Pydantic) | the fields of the model | the class name |
| `-> list[Model]` | a list of them | `"list"` |
| `-> Any` | the value as it is | `"Any"` |
| `-> Optional[int]`, `-> int \| None` | the validated value or `null` | depends on the Python version |
| `-> "Model"`, or any annotation under `from __future__ import annotations` | as for the same annotation without quotes | `"unknown-type"` |

Annotate every method if callers may run a version before 1.0. Without an annotation they
get text, so `return a + b` sends `"3"` and `return None` sends `"None"`. The method's side
then logs a warning, once per method in each process. A 1.0 caller gets such text from a
method on 0.1.x. It also gets text, with the `result_type` `"str"`, for a value that JSON
cannot carry, such as `nan`, a list with `nan`, or an object that is no model or dataclass.
An iterator, such as an open file, is also sent as text. A client in another language gets
values if its requests contain `"typed_results": true`.

The value of a model or dataclass contains every field, also one with `repr=False` that
`str()` leaves out. Return only what the caller may see, or exclude a field of a Pydantic
model or Pydantic dataclass with `Field(exclude=True)`. `SecretStr` and private attributes of a
model stay hidden. A field that is `nan` in a Pydantic model or Pydantic dataclass arrives as
`null`, with or without an annotation of the method.

A string annotation that cannot be resolved at run time, such as a name imported under
`TYPE_CHECKING`, sends the value as it is. If a value does not match its annotation, the
method's side logs a warning, runs its `on_error` callbacks and sends no reply. The
connection stays open, so set a timeout in the caller. Rely on `result`, since
`result_type` is informative.

## Call back from the server

Give the client its own `RpcMethodsBase` subclass with an async method such as
`progress(percent: int)`. Inside a server method, call
`await self.channel.other.progress(percent=50)`. The channel pairs each response
with its request ID, so the two sides can have several calls in flight.

Calls can go one level deep. While a server method waits for `progress`, the server runs no
other request of this client. If `progress` called the server and waited, both sides would wait
until a timeout. Requests also wait until the `on_connect` callbacks of the endpoint end.

The [bidirectional examples][examples] show how to use
`on_connect` and callbacks. For a topic-based messaging API, see
[FastAPI WebSocket Pub/Sub][pubsub].

## Configure a connection

- **Deadlines** — Set `default_response_timeout` in seconds or call
  `await client.call("greet", {"name": "Ada"}, timeout=5)`. Without a reply in
  time the call raises `TimeoutError`. A timeout only stops the local wait. Check whether a
  remote operation completed before retrying it. `WebsocketRPCEndpoint` takes the same
  option for the calls of the server to its clients.
- **Errors** — An error of a method, other than a Pydantic `ValidationError`, closes the
  connection. The waiting caller gets `RpcChannelClosedException`, and the peer sees code 1011
  without the text of the error. Raise `RpcRefusedError(reason)` to close with 1008 and a
  reason that the peer sees. Pass `on_error=[callback]` to see the exceptions on your side.
  It does not run for an `on_connect` callback that fails. On the endpoint, such a failure only
  logs a warning with the type of the error and the line. The client raises the error from
  `async with` once its attempts end.
- **Transport** — The default client uses `websockets`. It accepts
  `additional_headers` and `proxy` as connection options. For the alternative transport,
  install `uv add 'fastapi-websocket-rpc[websocket-client]'` and pass
  `websocket_client_handler_cls=ProxyEnabledWebSocketClientHandler` to the client.
- **Transport limits** — Both transports give the server 10 seconds to complete the opening
  handshake. Change that with `open_timeout` for `websockets` and `timeout` for
  `websocket-client`. Both refuse messages over 1 MiB. Change that with `max_size`, in bytes.
  `websockets` sends a WebSocket ping every 20 seconds and ends the connection if no answer
  arrives in 20 more. `websocket-client` does so only if you set `ping_interval`. Change the
  limits with `ping_interval` and `ping_timeout`.
- **Frames** — An endpoint accepts text frames, or binary ones with
  `frame_type=WebSocketFrameType.Binary`. It sends binary frames when its
  `serializing_socket_cls` returns `bytes` and text frames otherwise, and so does the
  default client. The `websocket-client` transport sends only text frames unless you pass
  `frame_type=WebSocketFrameType.Binary` to the client. A binary endpoint needs that.
- **Bursts** — Each side runs the requests of its peer one at a time, in order.
  Requests that arrive meanwhile wait in memory. Past 16 MiB of them the channel stops
  reading until some of them ran. While a method waits for a reply from the peer it reads on,
  and closes the connection with 1008 past 128 MiB. Each request counts as the memory of its
  message plus 1 KiB. With a custom `serializing_socket_cls` it counts as the memory of the
  decoded message.
- **Logs** — Set `WS_RPC_LOGGING` before starting the process. Choose `SIMPLE`,
  `UVICORN`, or `NO_LOGS`. The optional `loguru` extra enables `LOGURU`. To log the same
  way, call `get_logger(name)` of `fastapi_websocket_rpc.logger`.

## Before exposing an endpoint

Use `wss://` outside local development. Authenticate clients in a FastAPI WebSocket
route before calling `endpoint.main_loop(websocket)`. Validate arguments and authorize
each operation against the authenticated identity.
See `websocket_server_example.py` in [examples][examples].

Treat public methods on both peers as remotely callable. That includes inherited and
synchronous methods, and functions in public attributes. Keep helpers separate, or start
their names with an underscore. Classes and other callable objects do not answer.

Set the message size limit of the ASGI server, such as `--ws-max-size` of Uvicorn, to what
your methods need. A decoded message takes several times its length in memory.

Keep FastAPI, Starlette and Pydantic up to date in your application. This package also
accepts older versions of them, and some of those have known vulnerabilities.

Reserve `RpcUtilityMethods` for trusted diagnostics because it can expose process
arguments and the working directory.

## Run the tests

From a checkout, run the suite with the locked development dependencies.

```sh
uv sync --locked --all-extras
uv run --locked --all-extras pytest -q
```

See [Contributing][contributing] for the full checks and [Changelog][changelog] for
published changes. This project uses the [MIT license][license].

[pypi]: https://pypi.org/project/fastapi-websocket-rpc/
[examples]: https://github.com/permitio/fastapi_websocket_rpc/tree/master/examples
[contributing]: https://github.com/permitio/fastapi_websocket_rpc/blob/master/CONTRIBUTING.md
[security]: https://github.com/permitio/fastapi_websocket_rpc/security/policy
[migration]: https://github.com/permitio/fastapi_websocket_rpc/blob/master/MIGRATION.md
[pubsub]: https://github.com/permitio/fastapi_websocket_pubsub
[changelog]: https://github.com/permitio/fastapi_websocket_rpc/blob/master/CHANGELOG.md
[license]: https://github.com/permitio/fastapi_websocket_rpc/blob/master/LICENSE
