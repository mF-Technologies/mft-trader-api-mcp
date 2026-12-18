# Local HTTP MCP

Local HTTP lets multiple AI clients share one MCP server on the same machine.
Each connection uses the server's account and access mode. The installer
uses Local HTTP and starts read-only.

<a name="install-and-configure"></a>
<a name="start-your-client"></a>

For first-time setup, start with the [Quick Start](../README.md#quick-start).
Use the [client configuration guide](local-host-setup.md#connect-your-host) to
apply the generated settings and launch your AI client.

The setup terminal is only used for first-time configuration and later server
management. Once setup reports that the Local HTTP server is running in the
background, you can close the terminal; the server does not depend on that
window remaining open. Use `status` or `doctor` when you need to check it.

## Manage the server

If the server is not already running after a restart, run
`trader-api-mcp-http start`, then open your client with the launch command from
setup. Use `trader-api-mcp-http status` to check the server,
`trader-api-mcp-health` to check the account connection, and
`trader-api-mcp-http stop` to stop the server.

The read-only launch command starts or reuses the matching server before
opening your client. Run `trader-api-mcp-http doctor` to check both the service
and the account connection. Check
`trader-api-mcp-http --help` to see which commands your install supports.

Keep any `--port` and `--env-file` arguments printed by setup. The defaults are
`~/.mft-trader-api/.env` and port `8765`.

Setup stores the read-only token in the private account `.env` file. Clients
using the same account file and port use that token. Keep it private and run
setup for each client to generate its entry.

For temporary wheel installs, use the longer command printed by setup and
replace `launch` with the management action, dropping `-- CLIENT`.
`stop` requests graceful shutdown using the management credential and waits for
the server to stop. It reports a timeout rather than forcing shutdown.
The owner-only control credential is stored separately in
`.mft-local-http/<port>/<account-path-hash>/.env` next to the account file. It can stop the local
server but cannot call MCP tools. Keep it private and retain it when changing the
account file; `stop` works even if that account file has changed or is missing.
If the account file is moved or renamed, use its original path to stop the
old server first. Unknown listeners and control files are never overwritten.

The server binds only to `127.0.0.1`, defaults to port `8765`, and checks the
token, local account and journal binding, and access mode on every request.
If the requested port belongs to another service, choose a free port.

### Change the port

1. If the shared server is running, use the management command from setup with
   `stop` and the original `--port` argument. Closing the AI client leaves the
   server running and the journal locked.
2. Run `trader-api-mcp-setup --http-port 8766` (or another
   free port) and keep the same account file and journal. For manual wheel
   setup, repeat your original setup command with the new `--http-port`.
3. Apply the regenerated client entry and reopen the client using the new
   launch command. Use the new `--port` in subsequent management commands.

## Read-only verification

Windows and Linux have guided installer support. Use the release notes for
verified client versions, operating systems and workflows. To verify another
client, follow the [read-only checklist](host-acceptance.md#read-only-application-checklist).

HTTP trading and native approval forms require separate
[host acceptance](host-acceptance.md#human-approval-acceptance).

## Trading and account changes

The installer produces a read-only config and start command by default.
Before switching modes, stop the running read-only server:

```text
trader-api-mcp-http stop
```

Use the original account file and port. If setup printed `--env-file` or
`--port`, keep those arguments from its launch command. With a temporary
wheel install, follow [Manage the server](#manage-the-server) for the stop command.
After stop succeeds, rerun the installer in trading mode:

```powershell
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\install.ps1 --allow-trading
```

```sh
sh ./install.sh --allow-trading
```

Setup asks you to confirm the intended account and explicitly enable trading.
The corresponding account-file settings are `TRADER_MCP_ENABLE_TRADING=true`
and `TRADER_MCP_CONFIRM_UNVERIFIED_ACCOUNT=true`.

Alternatively, generate
a client config with `--allow-trading` and use
`--allow-trading` with the managed server's `start`, `status` and `launch`
commands. The managed server creates a separate private trading token. The
read-only and trading tokens must differ. All clients with the
trading token can access the server's trading tools; existing account opt-in and
human approval remain required for each operation. An HTTP configuration is
bound to local account settings and the journal path, not a backend-verified
account identity.

When starting a trading HTTP server directly, provide an explicit account file
with `--env-file`; the trading token must also be stored in that file. The server
checks the file while running, so environment variables alone are not sufficient
for trading HTTP mode.

Disabling trading or account confirmation, rotating or removing the trading
token, or changing the bound settings blocks subsequent trading requests.
An outstanding review is checked again before submission. The control token
can still stop the server. This cannot recall a request already sent to the API;
retain its journal and reconcile its original result.

After changing accounts, credentials or journal paths, generate the client configuration
again and restart the server. A config for another account or access mode is
rejected. Keep both tokens private and out of shared configs, chats, command
arguments and source control.
Changes to quote freshness or bar grace settings also require a server restart
and regenerated client configuration.
When setup detects an older or different server build on the port, stop it with
the printed management command before starting the updated version. If you are
upgrading from a version that stored the credential in `.mft-local-http/<port>/.env`,
stop the running server with that version before upgrading. For earlier prototypes,
use the original stop command or identify their process before stopping it.

An existing stdio process using the same execution journal can prevent the HTTP
server from opening it. Close the stdio host before switching and retain
the original journal. Do not select a new journal to bypass the lock or retry an
unresolved trade. Trading requires separate host acceptance; HTTP approval forms
and trading workflows are not yet verified in an actual host.
