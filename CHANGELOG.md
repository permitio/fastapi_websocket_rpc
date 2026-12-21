# Changelog

The [PyPI history][pypi] lists published distributions. See [GitHub releases][releases]
for earlier notes and source archives.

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
