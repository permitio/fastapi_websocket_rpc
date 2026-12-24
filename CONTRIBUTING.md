# Contributing

For a bug report, include the package and Python versions, transport, a small reproducer
and the behavior you expected. Report vulnerabilities [privately](SECURITY.md).
Please follow the [code of conduct](CODE_OF_CONDUCT.md).

## Set up a checkout

Use Python 3.14 for local development and the uv version pinned in [pyproject.toml](pyproject.toml).
The package supports Python 3.11 and later, and CI tests 3.11 to 3.15. Use the Node.js and
pnpm versions in [the workflow manifest](package.json) to check the automation. The workflow
tests also use Bash, Git, jq and OpenSSL.

Keep the private manifest and lockfile at the root so Dependabot can open npm updates.
Upgrade the Node.js runtime and the major version of `@types/node` together.

```sh
uv sync --locked --all-extras
pnpm audit --audit-level=moderate
pnpm install --frozen-lockfile --ignore-scripts
uv run --locked --all-extras prek install
```

## Run the tests

Run these commands from the repository root. Tests use local connections. No credentials
or external WebSocket service are required.

```sh
uv run --locked --all-extras pytest -q
uv run --locked --all-extras coverage run -m pytest -q
uv run --locked --all-extras coverage report
pnpm run test
```

Applications upgrade their servers and clients at different times. Check a change of the
messages, of the replies or of how a connection ends against release 0.1.29. These tests
install it from PyPI in an environment of its own and run it as the server and as the client.

```sh
uv run --locked --all-extras pytest -q -m wire_compat
```

To try the library interactively, run `uv run --locked --all-extras python
examples/simple_server_example.py` in one terminal. Run `uv run --locked --all-extras
python examples/simple_client_example.py` in a second terminal. Stop the server with Ctrl+C.

## Check a change

```sh
uv run --locked --all-extras ruff format
uv run --locked --all-extras ruff check
uv run --locked --all-extras ty check
pnpm run check
uv run --locked --all-extras prek run --all-files
uv build --no-sources
```

Use `uv lock` after editing dependencies. Include the updated lockfile and explain any
change to supported Python or dependency versions. To audit the locked Python packages,
run `bash .github/scripts/audit.sh .venv/python-audit.json`. CI also checks both
lockfiles and fresh installations at the lowest direct and highest compatible versions.

The [`slack-notify`](https://github.com/permitio/actions/tree/main/slack-notify) action
words and posts the Slack messages: the release outcome, the weekly security scan when it
has something to report, and a failed CI run on `master`. To change a message, edit the
`config` of its step. The action's README lists the keys. With `dry-run: true` on the step
it posts nothing, sets the message as its output `payload`, and fails if the configuration
is wrong. The logs of this repository are public, so never print the message of the
security scan.

Open a pull request against `master`. Include a regression test for a bug fix and
mention any change in the RPC message format, callbacks, timeouts or public API.

## Publishing

Merging a pull request does not publish a package. Maintainers publish a stable
GitHub release from a merged commit after the package version and release tag agree
(`X.Y.Z` or `vX.Y.Z`). The [release workflow](.github/workflows/release.yml) runs the
validation jobs and checks the wheel and source archive before upload.

Releases of this repository are immutable, so a tag can be published only once. Publish
only after CI passed on that commit of `master`. If the release workflow fails and the
commit is good, correct the cause and re-run the failed jobs. If the fix needs a new commit,
release it as the next version. While PyPI has no file of the version, the other form of the
tag (`vX.Y.Z` instead of `X.Y.Z`) can publish the same version from the new commit.

The PyPI project needs a trusted publisher for `permitio/fastapi_websocket_rpc`,
workflow `release.yml`, environment `pypi`. The publish job uses GitHub OIDC and
attests the artifacts. Check the trusted publisher on PyPI before the first release, because
no other step tests it. The verification job compares both PyPI downloads with the
tested artifacts and verifies their provenance and software bill of materials.
If verification fails, check the published files before attempting another upload.
