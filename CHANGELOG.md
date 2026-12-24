# Changelog

The [PyPI history][pypi] lists published distributions. See [GitHub releases][releases]
for earlier notes and source archives.

## 0.2.0 (2026-12-24)

Read [MIGRATION.md](MIGRATION.md) before you update. Peers that run 0.1.x keep working.

Thanks for the reports behind this version: @mjmdavis ([#22](https://github.com/permitio/fastapi_websocket_rpc/issues/22)),
@jhk-mjolner ([#30](https://github.com/permitio/fastapi_websocket_rpc/issues/30)), @keysmashes ([#46](https://github.com/permitio/fastapi_websocket_rpc/issues/46)) and
@eclectocrat ([#56](https://github.com/permitio/fastapi_websocket_rpc/issues/56), [#57](https://github.com/permitio/fastapi_websocket_rpc/issues/57), [#58](https://github.com/permitio/fastapi_websocket_rpc/issues/58)).
Thanks for the pull requests: @guyzyl ([#27](https://github.com/permitio/fastapi_websocket_rpc/pull/27)), @roekatz ([#45](https://github.com/permitio/fastapi_websocket_rpc/pull/45))
and @Stephen-Psaradellis ([#60](https://github.com/permitio/fastapi_websocket_rpc/pull/60)).

- Requires Python 3.11 or later, Pydantic 2.12 (2.14 on Python 3.15), FastAPI 0.135,
  Starlette 1.3.1, Tenacity 9 and websockets 17.4.
- A method without a return annotation sends its value instead of `str(value)` when both
  sides run 0.2. A peer that runs 0.1.x, or a client of your own that does not ask for values,
  still gets the text, and the method's side logs a warning. The value can contain fields
  that the text left out, so check these methods before you update.
- A method can call its caller back and wait for the reply. Requests run one at a time, in
  order, and a burst of them keeps the connection open.
- An error of a method closes the connection, so the caller no longer waits for a reply that
  never comes. A Pydantic `ValidationError` still leaves it open.
- A call that gets no reply in time raises `TimeoutError`, not `RpcChannelClosedException`.
  `client.call` uses `default_response_timeout`.
- `RpcRefusedError` closes a connection with a code and a reason that the peer sees.
  Channels and transports have `close(code, reason)`, `close_code` and `close_reason`.
- A message that is no RPC message closes the connection with code 1008.
- Messages leave in the order their sends started.
- Cancelling or closing a client ends its connection attempts at once.
- `ConnectionManager.disconnect` can be called twice for the same socket.
- Clients and endpoints accept `on_error` callbacks. `WebsocketRPCEndpoint` has public
  `register_connect_handler`, `register_disconnect_handler` and `register_error_handler`.
- The `websocket-client` transport can call an endpoint that accepts binary frames, with
  `frame_type=WebSocketFrameType.Binary`.
- The `websocket-client` transport refuses messages over 1 MiB unless you raise `max_size`,
  and limits the opening handshake to 10 seconds.
- Removed the helpers in `utils` that are not about RPC. `gen_uid` stays.
- The package ships type information.

## [0.1.29][v29] (2025-05-14)

- Raised the minimum FastAPI version to `0.109.1` and allowed Tenacity 9.

## [0.1.28][v28] (2025-01-13)

- Included `requirements.txt` in source distributions.
- Moved `websocket-client` to an optional extra and removed Uvicorn from runtime
  dependencies. Applications that run Uvicorn install it separately.
- Raised the minimum supported Python version to 3.9.

## [0.1.27][v27] (2024-08-29)

- Fixed the default client's shutdown path to await the WebSocket close operation.

[pypi]: https://pypi.org/project/fastapi-websocket-rpc/#history
[releases]: https://github.com/permitio/fastapi_websocket_rpc/releases
[v29]: https://github.com/permitio/fastapi_websocket_rpc/compare/0.1.28...0.1.29
[v28]: https://github.com/permitio/fastapi_websocket_rpc/compare/0.1.27...0.1.28
[v27]: https://github.com/permitio/fastapi_websocket_rpc/compare/0.1.26...0.1.27
