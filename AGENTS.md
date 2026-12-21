# Working on FastAPI WebSocket RPC

Use the environment in [Contributing](CONTRIBUTING.md). The distribution name is
`fastapi-websocket-rpc` and the import name is `fastapi_websocket_rpc`.

- Keep the client, FastAPI endpoint and channel consistent. Test both directions of a
  protocol change. Cover disconnects, timeouts, invalid messages and callbacks.
- Keep RPC method arguments named and data JSON-compatible. Treat all peer input as
  untrusted. Avoid logging connection URLs, headers, payloads or raw exception text.
- Use loopback and synthetic fixtures. Never send preview messages to real webhooks.
- Keep runtime dependencies in `pyproject.toml` and automation dependencies under
  `.github/scripts`. Commit the corresponding lockfile with dependency changes.
- Keep publishing separate from ordinary changes. Do not create a release or modify
  credentials when running checks.

Run the relevant checks at the repository root.

```sh
uv sync --locked --all-extras
uv run --locked --all-extras ruff check
uv run --locked --all-extras ruff format --check
uv run --locked --all-extras ty check
uv run --locked --all-extras pytest -q
uv build --no-sources
pnpm --dir .github/scripts run check
pnpm --dir .github/scripts run test
uv run --locked --all-extras prek run --all-files
```
