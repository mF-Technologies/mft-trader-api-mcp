# Support

Start with the [installation](docs/package-installation.md) and
[host setup](docs/local-host-setup.md) guides.

Use the [GitHub issue tracker](https://github.com/mF-Technologies/mft-trader-api-mcp/issues)
for sanitized adapter and documentation problems. Do not put security reports,
credentials, account identifiers or raw execution evidence in an issue; follow
[SECURITY.md](SECURITY.md) instead.

## Setup troubleshooting

- **Command missing after install:** close and reopen the terminal app, then
  run `trader-api-mcp-setup`. For the manual wheel route, install or update uv
  and check `uvx --version`.
- **Install failure:** keep the error locally and check network/package access
  and the uv version. Do not disable security software. Include the exact
  released package version and sanitized error when reporting the problem.
- **Missing settings:** use the [account-field table](docs/local-host-setup.md#fill-account-settings)
  to fill the selected `.env` locally and rerun setup.
  Inherited host variables do not fill gaps; files are not automatically reset.
- **Cannot connect:** check whether the Local HTTP server is running with
  `trader-api-mcp-http status`. Reopen your client with the launch command from setup.
  Regenerate the entry after moving files. Keep account files, configured journals and
  installed wheels outside uv's cache/tool environment. Cache removal may need
  a download at next launch, but must not discard your recovery journal.
  If a journal path is rejected, retain the file, move it to a permanent folder
  and update `TRADER_MCP_JOURNAL_PATH`; never replace it with an empty journal.
  By default, the journal stays beside `.env`.
- **Health errors:** authentication, transport, API and response-shape failures
  are errors. `authentication_or_transport` does not establish a wrong API key;
  the SDK cannot distinguish those causes. No other contract is substituted.
- **Timing:** setup allows 120 seconds total and 30 seconds per tool. Append
  `--timeout-seconds` up to 600 if needed. Exit 0 means ok/warning, 1 failed checks,
  2 configuration errors, and 130 interruption without a complete result.

Return to [connection checks](docs/local-host-setup.md#check-the-connection) after
fixing setup. Credentials and raw logs must stay out of chat.

### Market data checks

Ask your connected client to list the contract codes available to your account.
Choose the returned `market` code, which may differ from the terminal label.
Ask for its latest bid/ask and freshness. A quote check passes when the client
returns the exact code with `FRESH` status.

For diagnosis, rerun the [setup command](docs/local-host-setup.md#install-and-configure)
for the same account file and client, adding `--contract "<YOUR_API_CODE>"`.
This checks quotes, M1 bars and trading hours. Setup uses a temporary journal.
`SUMMARY` with `status=ok` and `scope=account` confirms account access only.
Treat a `warning` as partial diagnostic evidence. Use the reported freshness
for the quote check.

### Upgrade setup

Remove the obsolete `TRADER_API_ENVIRONMENT` entry. Use `--allow-trading` in
place of `--allow-demo-trading` when generating a trading configuration.
Check the account independently and follow the
[trading opt-in steps](docs/demo-trading.md#enable-demo-preparation).

Stop the running server before upgrading. If upgrading from a client-managed
server, fully quit that client before running setup. Keep the same account file
and journal to recover an unresolved operation. Clients can share the new Local
HTTP server.

## Report a problem

Include the following details in an adapter setup or bug report:

- Adapter version and wheel SHA-256; OS, Python and AI host versions.
- The command or question, expected result, and actual error/status.
- Whether package installation, read-only health and host discovery succeeded.

Keep credentials, issued endpoints, account identifiers, account snapshots,
confirmation tokens and execution journals out of issues and chat prompts.
Do not attach `.env`, raw model transcripts or unreviewed health output.
Account access, permissions and backend trading errors belong with your existing
account support contact. See [SECURITY.md](SECURITY.md) for vulnerability reporting.

For an unclear execution result, preserve the journal and query the same intent
with `get_execution_status`. Do not submit a replacement trade. A missing
reference or response body does not prove that the trade failed. Follow
[reconciliation](docs/tool-catalog.md#normalized-execution-states) before retrying.
