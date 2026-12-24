# Moving from 0.1.29 to 0.2.0

Clients and servers of 0.1.x and 0.2.0 work together, so you can update them one at a time.

This page starts with what you must change. Then it lists what behaves differently without a
change in your code, and it ends with what is new.

## Requirements

- Use Python 3.11 or later. Recreate your virtual environment when you change the version.
- Use Pydantic 2 models for structured values. Replace `parse_obj(data)` with
  `model_validate(data)`, and use `model_dump(mode="json")` for JSON-compatible dictionaries.
- `fastapi-websocket-pubsub` 1.0.1 and earlier were made for 0.1.x. Update the two together, or pin
  `fastapi-websocket-rpc==0.1.29` until you do.
- [pyproject.toml](pyproject.toml) has the ranges of the other dependencies. `packaging` is no
  longer one of them.
- The `LOGURU` logging mode needs the `loguru` extra. Without it, `set_mode` raises a
  `RuntimeError`, and so does the import of the package if `WS_RPC_LOGGING` selects the mode.

## Change your code

### Timeouts and exceptions

- A call that gets no reply in time raises `TimeoutError`. In 0.1.29 it raised
  `RpcChannelClosedException`, which now only means that the connection ended. Catch both
  where you handled a slow peer.
- `client.call(name, args)` without `timeout` uses `default_response_timeout`, like
  `client.other` and `RpcChannel.call`. In 0.1.29 it waited without a limit. Pass
  `timeout=None` for a call that may take longer.
- The timeout of a call includes sending it, so it also ends a call to a peer that stopped
  reading. In 0.1.29 it started after the request was sent.
- A call on a lost connection raises `RpcChannelClosedException` with both transports, not the
  exception of the WebSocket library.
- `RpcChannelClosedException` is an `RpcException` now, so `except RpcException` catches it too.
- Both transports raise `websockets.exceptions.InvalidURI` for a URI that is not valid. In
  0.1.29 the `websocket-client` transport raised `ValueError`.

### Methods without a return annotation

Such a method now sends its value if both sides run 0.2. In 0.1.29 it sent `str(value)`, and
it still does if the other side runs 0.1.x. The change starts by itself as soon as both sides
are updated.

**Before you update**, check what these methods return:

- The value of a model or dataclass contains every field, also one with `repr=False` that the
  text left out. Annotate the method with `-> str` to keep the text, or return only what the
  peer may see.
- `Field(exclude=True)` leaves a field of a Pydantic model or Pydantic dataclass out of the
  value. It has no effect in a standard dataclass. `SecretStr`, `SecretBytes` and private
  attributes of a model stay hidden.
- A field that is `nan` in a Pydantic model or Pydantic dataclass arrives as `null`, as it does
  with an annotation. A `nan` elsewhere, such as in a list or a standard dataclass, makes the
  whole value arrive as text.
- An iterator, such as an open file, still arrives as text. One inside another value is read to
  its end and arrives as a list.

Then change the callers:

- Compare with `None` instead of `"None"` and with `3` instead of `"3"`, and use
  `result["name"]` instead of parsing the text of a model.
- Expect other text for some types: `"abc"` instead of `"b'abc'"` for bytes, `"red"` instead of
  `"Color.RED"` for an enum, and `"P1D"` instead of `"1 day, 0:00:00"` for a `timedelta`. Sets
  and tuples arrive as lists.
- While some peers run 0.1.x, a caller can see both forms. The `result_type` is `"Any"` for a
  value and `"str"` for text. Annotate the method with its real type to send the value to every
  caller.
- The side that runs the method logs a warning when it sends text to a peer that did not ask for
  values, once per method in each process. A caller gets no warning, because 0.1.x sends the
  same reply for `-> str`.

Every request now contains the field `"typed_results": true`, which 0.1.x ignores. If your own
peer reads the raw frames, or replaces `RpcRequest` or `RpcMessage`, let it accept that field.
A client of your own, such as one in a browser, still gets text until its requests contain it.

### Options of the client and the endpoint

- The default transport uses the asyncio client of `websockets`. Pass handshake headers as
  `additional_headers`, not as `extra_headers`.
- The default transport can use a system proxy. Set `proxy=None` for a direct connection.
- Pass the options of `WebSocketRpcClient` after `on_connect` by keyword: `on_disconnect`,
  `keep_alive`, `serializing_socket_cls` and `websocket_client_handler_cls`.
- Pass the options of `WebsocketRPCEndpoint` after `frame_type` by keyword:
  `serializing_socket_cls` and `rpc_channel_get_remote_id`.
- The client and the endpoint copy the lists of callbacks. Adding to your list later has no
  effect. The endpoint has `register_..._handler` methods for that.

### The `websocket-client` transport

This is about clients with `ProxyEnabledWebSocketClientHandler`.

- When the server closes the connection, waiting calls end with `RpcChannelClosedException` and
  the `on_disconnect` callbacks run. In 0.1.29 the calls kept waiting and the callbacks did not
  run.
- It refuses messages over 1 MiB, like the default transport. In 0.1.29 it had no limit. If
  your server sends bigger messages, pass a higher `max_size` in bytes to `WebSocketRpcClient`,
  or `max_size=None` for no limit.
- It still sends text frames, also when your serializing socket returns `bytes`. Pass
  `frame_type=WebSocketFrameType.Binary` to `WebSocketRpcClient` to call an endpoint with that
  frame type, which was not possible in 0.1.29.
- It follows redirects only if you pass `redirect_limit`. It then sends the same headers and
  cookies to every target.
- `timeout` limits only the opening handshake, by default to 10 seconds. In 0.1.29 there was no
  default, and the option also ended the reader of a connection that was idle for that long.
- It accepts `ping_interval` and `ping_timeout`, as `websockets` does. It sends no WebSocket
  pings unless you set `ping_interval`. Set it only if the server answers while a method runs.
  A server of 0.1.x on Uvicorn with `--ws websockets-sansio` or `--ws wsproto` does not once a
  second message waits.
- Each connection uses up to four threads of its own, not those that `asyncio.to_thread` shares.

### Names and attributes

- `client.channel` before the client connected, and `channel` of a methods object that serves
  no connection, raise `RuntimeError`. They were `None`.
- `get_other_channel_id()` raises `RuntimeError` on a channel without `sync_channel_id=True`.
  In 0.1.29 it waited for an ID that never came. It raises `RpcChannelClosedException` if the
  channel closed before the ID arrived.
- `OnConnectCallback`, `OnDisconnectCallback` and `OnErrorCallback` are types, no longer
  functions.
- The parameter `coros` of the `register_*_handler` methods of `RpcChannel` is now `callbacks`,
  as on the endpoint. Calls that pass it by position stay the same.
- `EXPOSED_BUILT_IN_METHODS` is a `frozenset`, so you cannot add methods to it.
- The retry predicate of `websocket_rpc_client` for HTTP 401 and 403 is private. Read it from
  `WebSocketRpcClient.DEFAULT_RETRY_CONFIG["retry"]`.
- These names are gone: `requests`, `responses` and `logerror` of `WebSocketRpcClient`,
  `LoggingMode`, `LoggingConfig.config_template` and `LoggingConfig.UVICORN_LOGGERS` in
  `logger`, and the `logger` variable of each module. `client.channel` has the `requests` and
  `responses` of the connection.
- Only `gen_uid` is left in `utils`. `RandomUtils`, `StringUtils`, `gen_token`,
  `pydantic_serialize`, `pydantic_parse` and `is_pydantic_pre_v2` are gone. Use the `secrets`
  module for tokens, and `model_dump_json()` and `model_validate()` of Pydantic.

### Your own transport or serializing socket

- The socket given to `RpcChannel`, and a transport class, must derive from `SimpleWebSocket`.
- `close` must accept `close(code, reason)`, and drop the connection when it is cancelled.
- `send` must raise `RpcChannelClosedException` when the connection is closed.
- The channel reads `close_code` and `close_reason`. Override them to report how a connection
  ended.
- With a custom serializing socket, requests that wait stay decoded, and count towards the
  limits of the backlog with that larger size.

## What behaves differently

### An error ends the connection

In 0.1.29 the side where a method failed stopped reading, but left the connection open. The
peer learned nothing, and its later calls got no reply. Now an error of an exposed method or
of an `on_connect` callback closes the connection. Calls that wait on the other side get
`RpcChannelClosedException`. If your code connects again after a close, it now does so after
each such error.

- An error closes with 1011 and the reason `internal error`. The peer never sees the text of
  the exception.
- An unknown method closes with 1008. Only functions and methods of the methods object answer
  calls, also in a `functools.partial`. A class or another callable object there is an unknown
  method, also if a decorator made it, and so is a property, which does not run.
- A message that is no RPC message closes with 1008, on both sides. The `on_error` callbacks
  see the error once. They cannot call that peer any more. In 0.1.29 JSON of another shape was
  logged each time and the connection stayed open. Unknown fields in a message stay valid.
- A message over the size limit of the server closes with 1009 and logs one warning.
- A method or callback that ends as cancelled on its own counts as failed. An
  `ExceptionGroup`, which `asyncio.TaskGroup` raises, counts as its first error.
- `RpcChannel.on_message` closes the channel after an error, then raises it.

One error still leaves the connection open, as in 0.1.29: a Pydantic `ValidationError` of a
method. A result that does not match its return annotation raises it too. The caller gets no
reply, so set a timeout.

### Methods and messages

- When the peer disconnects, the method that runs is cancelled, and the requests that wait do
  not run. In 0.1.29 the method ran to its end.
- A method that calls a peer that left gets `RpcChannelClosedException`. This logs no warning
  and does not call the `on_error` callbacks.
- Both sides answer a ping while a method runs. In 0.1.29 the ping waited for the requests that
  came before it, and it still does if your methods class overrides `_ping_`.
- The reply of an annotated method carries the same `result` and `result_type` as in 0.1.29. The
  [README](README.md#annotate-what-a-method-returns) lists them for each kind of annotation.
- String annotations work for every type, also under `from __future__ import annotations`. In
  0.1.29 one that names a model, a `typing` name or a `TYPE_CHECKING`-only import was an error,
  and `-> "str"` sent no reply for a value of another type. Their `result_type` is still
  `"unknown-type"`.
- Messages leave in the order their sends started. A send that still waits when the channel
  closes raises `RpcChannelClosedException`.

### Callbacks and closing

- When an `on_connect` callback fails, the others are cancelled.
- The `on_disconnect` callbacks run once per connection. On an endpoint they now also run after
  an `on_connect` callback failed. One that fails is logged and does not stop the others.
- `close()` waits for the `on_disconnect` callbacks, even if another task closed the channel
  first. Only in an `on_disconnect` callback it does not wait, so two channels can close each
  other.
- `isClosed()` is true as soon as closing starts.
- `close()` gives the transport 20 seconds, so a peer that never reads cannot hold it up.

### Connecting and stopping a client

- An error in the configuration ends the attempts and is raised at once: a URI that is not
  valid, an unknown connection option such as `extra_headers`, or a missing extra. In 0.1.29
  the client tried again forever.
- If the server does not answer the first RPC ping within 5 seconds, the client logs a warning
  and goes on, as in 0.1.29. It now sends one ping, not one per second.
- If the connection closes while the `on_connect` callbacks run, they are cancelled and the
  attempt fails with `RpcChannelClosedException`.
- Cancelling `async with WebSocketRpcClient(...)` ends the attempts at once. In 0.1.29 the
  client tried again. A `retry` predicate no longer sees a cancellation.
- `close()` in another task ends the attempts too. The task that connects gets
  `RpcChannelClosedException`.
- Cancelling a connected client, also in `wait_on_reader()`, sends a close frame and does not
  wait for the answer of the server.
- A failed keep-alive ping closes the connection with 1011. In 0.1.29 the client only stopped
  sending pings. The ping fails after `default_response_timeout`, or after 60 seconds if you do
  not set it or if the server has not answered any ping yet. A late ping does not count while
  other calls of the client wait for their replies or are being sent, so give calls a timeout to
  find a server that stops during one.
- The default transport sends WebSocket pings, as in 0.1.29. A server of 0.1.x on Uvicorn with
  `--ws websockets-sansio` or `--ws wsproto` cannot answer once a second message waits. It
  loses the connection when a method runs longer than about 40 seconds.

### Logs

The loggers keep their names under `fastapi_ws_rpc`.

- Each connection that an error ends logs one warning. It has the type of the error, the method
  and the line of your code, not the text or a traceback. Use an `on_error` callback to get the
  exception of a method.
- A method that sends no reply after a `ValidationError` logs one warning per connection.
- Each failed attempt to connect logs one warning without a traceback. The transports log
  nothing when `connect` fails.
- The client logs one warning when a connection is lost or closed with an error code. It gives
  the code and the reason. A message over `max_size` closes with 1009, and the warning gives
  the limit.
- The endpoint no longer logs a line for each client that connects or leaves. Use the
  `on_connect` and `on_disconnect` callbacks.
- The `NO_LOGS` and `UVICORN` modes no longer disable the other loggers of the process.
- `UVICORN` writes through the handlers of Uvicorn. In a process without Uvicorn, configure the
  root logger to see the lines.
- `LOGURU` also works when it is selected after the import of the package.

## What is new

- A method can call the peer and wait for the reply while more requests arrive. So can an
  `on_connect` callback of an endpoint. Requests still run one at a time, in order. The
  [README](README.md#configure-a-connection) has the limits of the backlog.
- `RpcRefusedError(reason, code=1008)` closes the connection with a code and a reason that the
  peer sees. Raise it in an exposed method, an `on_connect` or an `on_error` callback.
- `RpcChannel.close(code, reason)` tells the peer why. `RpcChannel.close_after(error)` closes a
  channel for an error of your own code, as after an error of a method.
- `close` and `RpcRefusedError` raise `ValueError` for a code that a close frame cannot carry,
  such as an HTTP status.
- `close_code` and `close_reason` of the channel and of both client transports tell why a
  connection ended, also in the `on_disconnect` callbacks. A lost connection has code 1006.
- The client and the endpoint accept `on_error=[callback]`, an async callback that takes
  `channel` and `error`. It sees validation and method errors. An error can contain input of
  the peer, so log its type and do not store the rest. A callback that fails is logged.
- `register_connect_handler`, `register_disconnect_handler` and `register_error_handler` add
  callbacks to an existing `WebsocketRPCEndpoint`.
- `WebsocketRPCEndpoint` accepts `default_response_timeout` for the calls of the server to its
  clients. The same keyword of `main_loop` still overrides it.
- The `client_id` given to `WebsocketRPCEndpoint.main_loop` is in `channel.context`.
- `ConnectionManager.connect` takes a socket that the application accepted already, and
  `disconnect` can be called twice.
- The package has type hints for type checkers.

Test both sides of a call, including authentication failures, callbacks and disconnects. The
[examples](examples/) include a custom route and a client that sends headers.
