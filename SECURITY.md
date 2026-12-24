# Security policy

## Report a vulnerability privately

Select [Report a vulnerability][report] under **Security**. If you cannot use the form,
contact <support@permit.io>. Keep reports out of public issues and pull requests.

Include the affected version or commit, Python version, client transport and steps to
reproduce. Describe the expected result and the impact you observed. Use a local test
endpoint with synthetic data. Redact credentials, headers, payloads and private hostnames.

For an exposed credential, contact its owner immediately to arrange revocation and
rotation. Identify the file, line and commit in the private report. Omit the secret.

## Supported versions and disclosure

Security fixes target `master` and the latest stable minor line of the
[Python package][pypi]. Include affected older versions in your report.

We respond within 7 calendar days of receiving a report. For confirmed vulnerabilities,
we publish a fix or a security advisory within 90 days of the report. We coordinate
disclosure with the reporter. Keep the details private until the agreed disclosure date.

## Protect a deployment

- Use TLS and trusted endpoints. Authenticate before accepting the socket and authorize
  individual calls on both sides, including callbacks. Check the origin of browser clients.
- Treat method arguments as untrusted. Validate them before using them in an operation.
- Pass identity from the authenticated connection. A caller can choose its own parameters
  and URL path, including a client ID.
- Expose only the methods a peer needs. Diagnostic methods can disclose process details.
  Limit message sizes and connection lifetimes at the server.

[report]: https://github.com/permitio/fastapi_websocket_rpc/security/advisories/new
[pypi]: https://pypi.org/project/fastapi-websocket-rpc/
