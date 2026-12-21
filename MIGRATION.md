# Moving from 0.1.29 to the source on master

These changes apply to the current checkout. Check the [published versions](CHANGELOG.md)
before updating an application that installs from PyPI.

## Python and models

Use Python 3.11 or later. Recreate your virtual environment when changing Python versions.
Use Pydantic 2 models for structured values. Replace `parse_obj(data)` with
`model_validate(data)` and use `model_dump(mode="json")` for JSON-compatible dictionaries.
Check the dependency ranges and optional extras in [pyproject.toml](pyproject.toml).

## Client connections

The default transport uses the asyncio client in `websockets`. Replace `extra_headers`
with `additional_headers` when passing handshake headers. The client can use a system
proxy. Set `proxy=None` for a direct connection when appropriate.

Pass client options after `on_connect` by keyword, including `on_disconnect`,
`keep_alive`, `serializing_socket_cls` and `websocket_client_handler_cls`. For
`WebsocketRPCEndpoint`, name the options after `frame_type`, including
`serializing_socket_cls` and `rpc_channel_get_remote_id`.

## Error handling

The client and endpoint accept `on_error=[callback]`. Use an async callback that takes
`channel` and `error` to observe validation and method errors. Log the exception type
and avoid storing peer input. Configure a response timeout where a missing reply would
otherwise block a caller indefinitely.

Test both sides of a call, including authentication failures, callback delivery and
disconnects. The [examples](examples/) include a custom route and a client that sends headers.
