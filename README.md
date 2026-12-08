# mFT Trader API MCP

Connect your AI host to the mFT Trader API. Read account state, quotes, historical
bars and indicators, view local candle charts, and prepare explicitly enabled demo
or live trades for human approval.

**Read-only by default.** The adapter runs locally over Streamable HTTP.

## Quick start

1. Open the **[latest GitHub Release](https://github.com/mF-Technologies/mft-trader-api-mcp/releases/latest)**.
   Under **Assets**, download `mft-trader-api-mcp-<version>.zip` and `SHA256SUMS.txt`.
   [Verify the ZIP's checksum](docs/package-installation.md#installer-bundle-windows-and-linux)
   before extracting it.
2. **Run setup.** Open a terminal in the installer folder and run one command:

   Windows (PowerShell):

   ```powershell
   powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\install.ps1
   ```

   Linux:

   ```sh
   sh ./install.sh
   ```

   Choose your AI client and enter your Read key and account settings. Follow the
   [setup guides for Codex, Cursor and Claude Code](docs/local-host-setup.md#connect-your-host).
3. **Check the connection.** Open your client using the launch command from
   setup, then ask in a new chat:

   > Show my account balance. Do not place a trade.

   Look for an mFT Trader API MCP tool call that returns your balance.

Enter credentials in the wizard or the local account file.

See the [npm installer status and Node.js prerequisites](docs/package-installation.md#npm-installer).

To revisit setup from a new terminal, run `trader-api-mcp-setup`. It reuses the
account settings saved in `~/.mft-trader-api/.env`.
After a machine restart, run `trader-api-mcp-http start` before opening your
client. See [server controls](docs/local-http.md#manage-the-server) for account
and port options.

Other clients need Streamable HTTP on localhost and support for the required
request headers. See [client verification](docs/host-acceptance.md#host-status).

## What you can do

| Task | Guide |
| --- | --- |
| Check balances, positions, working orders and recent activity | [Account review](docs/account-review.md) |
| Read quotes and completed candles, open a local chart, or calculate indicators | [Tool catalog](docs/tool-catalog.md#account-and-market-data) |
| Prepare a demo trade and review the exact terms before approving | [Demo trading](docs/demo-trading.md) |
| Find tool inputs and outputs, reusable prompts and policy context | [MCP tool catalog](docs/tool-catalog.md) |
| Manage account access or troubleshoot the connection | [Authorization](docs/authorization.md) and [Support](SUPPORT.md) |

## Release status

Local trading requires backend permission, opt-in and human approval for each
operation. Confirm your account type independently before enabling it.
Check the release notes for the tested client, operating system and workflow.
See [host acceptance](docs/host-acceptance.md#host-status) for verification criteria.

The installer ZIP is the distribution method for Windows and Linux.
See the [release checklist](docs/release-checklist.md) for packaging and
verification.

## Developer references

- [Developer Platform](https://mf-technologies.github.io/Developers-Platform/) for REST concepts and API reference.
- [Trader API Client Starter Kit](https://github.com/mF-Technologies/trader-api-client-starter-kit) for REST, quote, chart and algorithm examples.
- [Contract replay gate](docs/contract-replay.md) for `200`/`202` and missing-reference behavior.
- [Capability matrix](docs/capability-matrix.md) for local, host and backend boundaries.
- [Maintainer guide](docs/maintainer-guide.md) for development and testing.
- [Security reporting](SECURITY.md).

Licensed under [Apache-2.0](LICENSE). Dependencies retain their own licenses.
