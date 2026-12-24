# Moving from 0.1.29 to 1.0.0

Clients and servers of 0.1.x and 1.0.0 work together, so you can update them one at a time.

## Python and models

Use Python 3.11 or later. Recreate your virtual environment when changing Python versions.
Use Pydantic 2 models for structured values. Replace `parse_obj(data)` with
`model_validate(data)` and use `model_dump(mode="json")` for JSON-compatible dictionaries.
Check the dependency ranges and optional extras in [pyproject.toml](pyproject.toml).

## Return annotations

The reply of an annotated method carries the same `result` and `result_type` as in 0.1.29.
The [README](README.md#annotate-what-a-method-returns) lists them for each kind of annotation.
A value that does not match its annotation still gets no reply and leaves the connection
open.

A method without a return annotation now sends its value if both sides run 1.0. In 0.1.29 it
sent `str(value)`, and still does if the other side runs 0.1.x.

- Change callers that expect the text. Compare with `None` instead of `"None"` and with `3`
  instead of `"3"`, and use `result["name"]` instead of parsing the text of a model.
- While some peers run 0.1.x, a caller can see both forms. The `result_type` is `"Any"` for a
  value and `"str"` for text.
- Annotate the method with `-> str` to keep the text for every caller, or with its real type
  to send the value to every caller.
- Check what such methods return. JSON contains every field of a model or dataclass, also one
  with `repr=False` that the text left out. Exclude a field with `Field(exclude=True)`.
- The side that runs the method logs one warning per connection when it sends text to an older
  peer. A caller gets no warning, because 0.1.x sends the same reply for `-> str`.

String annotations now work for every type, also under `from __future__ import annotations`.
In 0.1.29, one that names a model, a `typing` name or a `TYPE_CHECKING`-only import ended
the connection, and `-> "str"` sent no reply for a value of another type. They still carry
the `result_type` `"unknown-type"`.

## Client connections

The default transport uses the asyncio client in `websockets`. Replace `extra_headers`
with `additional_headers` when passing handshake headers. The client can use a system
proxy. Set `proxy=None` for a direct connection when appropriate.

Pass client options after `on_connect` by keyword, including `on_disconnect`,
`keep_alive`, `serializing_socket_cls` and `websocket_client_handler_cls`. For
`WebsocketRPCEndpoint`, name the options after `frame_type`, including
`serializing_socket_cls` and `rpc_channel_get_remote_id`.

Both client transports set `close_code` and `close_reason`. A lost connection has code 1006.
The client logs one warning when a connection is lost or closed with an error code. It gives
the code and the reason. For a message over `max_size` the code is 1009 and the warning gives
the limit.

The `websocket-client` transport follows redirects only if you pass `redirect_limit`. It then
sends the same headers and cookies to every target.

- The `websocket-client` transport refuses messages over 1 MiB, like the default transport.
  In 0.1.29 it had no limit. If your server sends bigger messages, pass a higher `max_size`
  in bytes to `WebSocketRpcClient`, or `max_size=None` for no limit.
- The `websocket-client` transport still sends text frames, also when your serializing socket
  returns `bytes`. Pass `frame_type=WebSocketFrameType.Binary` to `WebSocketRpcClient` to call
  an endpoint with that frame type, which was not possible in 0.1.29.
- Cancelling `async with WebSocketRpcClient(...)` ends the connection attempts at once. In
  0.1.29 the client tried again. A `retry` predicate no longer sees a cancellation.
- Cancelling a connected client, also in `wait_on_reader()`, sends a close frame and does
  not wait for the answer of the server.
- An error in the configuration ends the attempts and is raised at once: a URI that is not
  valid, an unknown connection option such as `extra_headers`, or a missing extra. In 0.1.29
  the client tried again forever.
- Both transports raise `websockets.exceptions.InvalidURI` for a URI that is not valid. In
  0.1.29 the `websocket-client` transport raised `ValueError`.
- With the `websocket-client` transport, `timeout` limits only the opening handshake, by
  default to 10 seconds. In 0.1.29 there was no default, and the option also ended the
  reader of a connection that was idle for that long.
- The `websocket-client` transport accepts `ping_interval` and `ping_timeout`, as `websockets`
  does. It sends no WebSocket pings unless you set `ping_interval`. Set it only if the server
  answers while a method runs. A server of 0.1.x on uvicorn with `--ws websockets-sansio` or
  `--ws wsproto` does not once a second message waits. With the `websockets` transport, whose
  pings are on by default, such a server loses the connection when a method runs longer than
  about 40 seconds, as with a client of 0.1.29.
- Each `websocket-client` connection uses up to four threads of its own, not those that
  `asyncio.to_thread` shares.
- `close()` in another task ends the attempts too. The task that connects gets
  `RpcChannelClosedException`.
- If the server does not answer the first RPC ping within 5 seconds, the client logs a
  warning and goes on, as in 0.1.29. It now sends one ping, not one per second.
- If the connection closes while the `on_connect` callbacks run, they are cancelled and the
  attempt fails with `RpcChannelClosedException`.
- A failed keep-alive ping closes the connection with 1011. In 0.1.29 the client only stopped
  to ping. The ping fails after `default_response_timeout`, or after 60 seconds if you do not
  set it or if the server has not answered any ping yet. A late ping does not count while
  other calls of the client wait for their replies or are being sent, so give calls a timeout
  to find a server that stops during one.
- Both sides answer a ping while a method runs. In 0.1.29 the ping waited for the requests
  that came before it, and it still does if your methods class overrides `_ping_`.
- A call on a lost connection raises `RpcChannelClosedException` with both transports, not
  the exception of the WebSocket library.
- Each failed attempt logs one warning without a traceback. The transports log nothing when
  `connect` fails.

## Calls and timeouts

- A call that gets no reply in time raises `TimeoutError`. In 0.1.29 it raised
  `RpcChannelClosedException`, which now only means that the connection ended. Catch both
  where you handled a slow peer.
- The timeout of a call includes sending it, so it also ends a call to a peer that stopped
  reading. In 0.1.29 it started after the request was sent.
- `client.call(name, args)` without `timeout` uses `default_response_timeout`, like
  `client.other` and `RpcChannel.call`. In 0.1.29 it waited without a limit. Pass
  `timeout=None` for a call that may take longer.
- `WebsocketRPCEndpoint` accepts `default_response_timeout` for the calls of the server to its
  clients. The same keyword of `main_loop` still overrides it.
- `RpcChannelClosedException` is an `RpcException`, so `except RpcException` catches it too.

## Names and attributes

- `client.channel` before the client connected, and `channel` of a methods object that serves
  no connection, raise `RuntimeError`. They were `None`.
- `get_other_channel_id()` raises `RuntimeError` on a channel without `sync_channel_id=True`.
  In 0.1.29 it waited for an ID that never came.
- The `client_id` given to `WebsocketRPCEndpoint.main_loop` is in `channel.context`.
- The socket given to `RpcChannel`, and a transport class, must derive from `SimpleWebSocket`.
  The channel reads its `close_code` and `close_reason`.
- The client and the endpoint copy the lists of callbacks. Adding to your list later has no
  effect.
- `OnConnectCallback`, `OnDisconnectCallback` and `OnErrorCallback` are types, no longer
  functions.
- The parameter `coros` of the `register_*_handler` methods of `RpcChannel` is now
  `callbacks`, as on the endpoint. Calls that pass it by position stay the same.
- `EXPOSED_BUILT_IN_METHODS` is a `frozenset`, so you cannot add methods to it.
- The retry predicate of `websocket_rpc_client` for HTTP 401 and 403 is private. Read it from
  `WebSocketRpcClient.DEFAULT_RETRY_CONFIG["retry"]`.
- These names are gone: `requests`, `responses` and `logerror` of `WebSocketRpcClient`,
  `LoggingMode`, `LoggingConfig.config_template` and `LoggingConfig.UVICORN_LOGGERS` in
  `logger`, and the `logger` variable of each module. `client.channel` has the `requests`
  and `responses` of the connection.
- Only `gen_uid` is left in `utils`. `RandomUtils`, `StringUtils`, `gen_token`,
  `pydantic_serialize`, `pydantic_parse` and `is_pydantic_pre_v2` are gone. Use the
  `secrets` module for tokens, and `model_dump_json()` and `model_validate()` of Pydantic.

The package now has type hints for type checkers.

## Logging

The loggers keep their names under `fastapi_ws_rpc`. The endpoint no longer logs a line for
each client that connects or leaves. Use the `on_connect` and `on_disconnect` callbacks.

- The `NO_LOGS` and `UVICORN` modes no longer disable the other loggers of the process.
- `UVICORN` writes through the handlers of Uvicorn. In a process without Uvicorn, configure the
  root logger to see the lines.
- `LOGURU` also works when it is selected after the import of the package. It needs the
  `loguru` extra. Without it, `set_mode` raises a `RuntimeError`, and so does the import of the
  package if `WS_RPC_LOGGING` selects it.

## Error handling

The client and endpoint accept `on_error=[callback]`. Use an async callback that takes
`channel` and `error` to observe validation and method errors. Log the exception type
and avoid storing peer input. Configure a response timeout where a missing reply would
otherwise block a caller indefinitely.

## How a connection ends

An error of an exposed method or of an `on_connect` callback closes the connection. The peer
gets a close frame. Raise `RpcRefusedError(reason, code=1008)` to choose what it says. An
unknown method is a refusal too. Any other error closes with 1011 and the reason
`internal error`. The peer never sees the text of the exception. Each closed connection logs
one warning. It has the type of the error, the method and the line of your code, not the text
or a traceback. Use an `on_error` callback to get the exception of a method.

Only functions and methods of the methods object answer calls, also in a `functools.partial`.
A class or another callable object there is an unknown method, also if a decorator made it,
and so is a property, which does not run.

As in 0.1.29, a pydantic `ValidationError` of a method leaves the connection open. This is
also what a result that does not match its return annotation raises. The caller gets no
reply, so set a timeout. Each method logs this once per connection.

- `RpcChannel.close(code, reason)` accepts a status code and a reason. `close_code` and
  `close_reason` tell why a connection ended, also in the `on_disconnect` callbacks.
- `close` and `RpcRefusedError` raise `ValueError` for a code that a close frame cannot carry,
  such as an HTTP status.
- `RpcChannel.close_after(error)` closes a channel in the same way for an error of your own
  code.
- `isClosed()` is true as soon as closing starts.
- A custom `SimpleWebSocket` must accept `close(code, reason)`. Override its `close_code` and
  `close_reason` properties to report them.
- The `on_disconnect` callbacks run once. One that fails is logged and does not stop the
  others. `close()` waits for them, even if another task closed the channel first. Only in
  an `on_disconnect` callback it does not wait, so two channels can close each other.
- `close()` gives the transport 20 seconds, so a peer that never reads cannot hold it up.
- When an `on_connect` callback fails, the others are cancelled. A method or callback that
  ends as cancelled on its own counts as failed. An `ExceptionGroup`, which
  `asyncio.TaskGroup` raises, counts as its first error.
- `get_other_channel_id()` raises `RpcChannelClosedException` if the channel closed before the
  ID arrived.
- An `on_error` callback that fails is logged. It can raise `RpcRefusedError` to choose the
  close frame.
- `RpcChannel.on_message` closes the channel after an error, then raises it.
- A message that is no RPC message closes the connection with 1008, on both sides. The
  `on_error` callbacks see the error once. They cannot call that peer any more. Earlier
  versions logged each such message and kept the connection. Unknown fields stay valid.
- Messages leave in the order their sends started. A send that still waits when the channel
  closes raises `RpcChannelClosedException`.
- A server method that calls a peer that left gets `RpcChannelClosedException`. The endpoint
  logs no warning for a peer that left and does not call the `on_error` callbacks.
- A custom `SimpleWebSocket` raises `RpcChannelClosedException` from `send` when it is closed.
- A message over the size limit of the server closes with 1009 and logs one warning.
- Use `register_connect_handler`, `register_disconnect_handler` and `register_error_handler`
  to add callbacks to an existing `WebsocketRPCEndpoint`.

## Requests that wait

A method can now call the peer and wait for the reply while more requests arrive. Requests
still run one at a time, in order. The [README](README.md) has the limits of the backlog.
Requests that wait when the peer disconnects do not run, and the one that runs is cancelled.
With a custom serializing socket, waiting requests stay decoded and count with that larger size.

Test both sides of a call, including authentication failures, callback delivery and
disconnects. The [examples](examples/) include a custom route and a client that sends headers.
