# Configure your AI client

Sign in to your AI client and have your Read key and account connection settings
ready. To install Trader API MCP and start setup, follow the
[Quick Start](../README.md#quick-start).

## Fill account settings

In your trading platform, open **API Key Management** and create a key with
**Read** permission. Choose **Enter or correct settings in this terminal** for
guided entry. Setup prompts for missing or invalid account fields. The API key
and trade key are hidden as you type.

If the connection check fails, choose which account field to update and retry,
edit the draft account file, or exit. If the check times out, retry the same
read-only check or exit. Setup saves changes to the account file only after the
check succeeds. Your AI host configuration changes only with your approval.

For manual entry, choose **Edit the account file manually**, open the draft path
shown by setup, and use the table below. The final account file defaults to
`~/.mft-trader-api/.env` (`%USERPROFILE%\.mft-trader-api\.env` on Windows).
Save the file and press Enter to continue.

| Account-file field | Value from API Key Management |
| --- | --- |
| `TRADER_API_KEY` | The API key you created with Read permission; replace the placeholder, not an exchanged session token. |
| `TRADER_API_USERNAME` | `username` in the Python configuration. |
| `TRADER_API_TRADE_KEY` | `trade_key` in the Python configuration, exactly as issued. |
| `TRADER_API_WEB_PROXY_URL` | WebProxy REST connection setting (`webproxy_endpoint` in the Python configuration). |
| `TRADER_API_FXSERVER_REST_URL` | FxServer REST connection setting. |
| `TRADER_API_FXSERVER_WS_URL` | FxServer WebSocket connection setting (`endpoint` in the Python configuration). |
| `TRADER_API_PRICE_AGENT_WS_URL` | Price Agent WebSocket connection setting (`price_agent_endpoint`). |
| `TRADER_API_CHART_SERVER_URL` | ChartServer REST connection setting, not ChartServer WebSocket. |

Use settings for the same account. MCP does not verify whether the account is demo
or live; confirm it independently and leave trading disabled during setup.
For an existing installation, see [Upgrade setup](../SUPPORT.md#upgrade-setup).
The Python snippet alone may not contain both REST settings: use the page's
connection settings too. If a required value is missing, ask account support.

REST URLs must be issued HTTPS URLs and stream URLs issued WSS URLs without
credentials or token queries. Preserve issued base paths; do not derive a REST
URL by changing a WebSocket URL, or add/remove path segments to make it connect.
To use an existing account file, append `--env-file "C:\path\to\account\.env"`.
Append `--host codex` (or your selector below) to skip host selection.

## Connect your host

Open the instructions for the tool you selected in setup. When editing manually,
back up the host config and copy only the generated `mft-trader-api` entry.
Fully quit the client, then run the launch command printed by setup. Check the
executable path first. If the command contains `CLIENT`, replace it with the
path to your client. For Codex Desktop, use the app executable instead of the
Codex CLI path. The launcher supplies the Local HTTP token.

<details>
<summary>Codex</summary>

1. Choose `codex` in setup. After the account check, review the displayed
   `config.toml` path and choose **Update config.toml** to add or update the
   launch settings for `mcp_servers.mft-trader-api`. Setup keeps existing tool
   policies and reports the backup path.
2. To edit manually, choose **Add settings manually**. Setup shows the target
   path and next steps. Type `show` for the TOML. When updating an existing
   entry, keep its tool policies and replace the old connection settings.
3. Open Codex using the launch command. Check its MCP tools. CLI users can also run
   `codex mcp list`. Then ask the account question below in a new chat.

</details>

<details>
<summary>Claude Code</summary>

1. Choose `claude-code`. Open `.mcp.json` in the folder you use with Claude Code.
2. If the file is new, paste the generated JSON object. If it already contains
   `mcpServers`, add only the generated `mft-trader-api` entry inside that object.
   Keep other entries and valid JSON commas; do not append a second JSON object.
3. Use the launch command from that folder. Approve loading the server if
   prompted, check `/mcp`, then ask the account question below.

</details>

<details>
<summary>Cursor</summary>

1. Choose `cursor`. Open `%USERPROFILE%\.cursor\mcp.json` for your user config,
   or `.cursor/mcp.json` in the workspace for that workspace only; use one scope.
2. For a new file, paste the generated JSON. For an existing file, add or replace
   only `mft-trader-api` inside `mcpServers`, preserving the other entries and
   valid JSON commas. Do not paste a second `mcpServers` object.
3. Save and reopen Cursor with the launch command. In **Customize > MCPs**, enable
   `mft-trader-api` for your workspace if needed. Use Agent chat to ask the account
   question below.

</details>

For another client, check that it supports Streamable HTTP on localhost and can
send the required headers. See [client verification](host-acceptance.md#host-status)
for tested versions and workflows.

<a name="ask-the-first-question"></a>

## Check the connection

Ask in a new chat:

> Show my account balance, open positions and working orders. Do not place a trade.

The connection is working when `get_account_snapshot` returns your account data.
If the answer fails, use [setup troubleshooting](../SUPPORT.md#setup-troubleshooting).

<a name="one-command-setup"></a>
<a name="install-and-configure"></a>

## Rerun setup

Open a new terminal and run `trader-api-mcp-setup` to configure a client again.
Run `trader-api-mcp-health` to check the account connection. Both commands use
your saved local account file by default. See [server controls](local-http.md#manage-the-server)
for the Local HTTP checks supported by your installed release.

<a name="install-from-a-wheel-on-windows"></a>

For a standalone wheel, reuse the
[Windows wheel setup command](package-installation.md#wheel-only-windows).

## Try more read-only tasks

For symbol-specific questions, [find your account's exact API code](../SUPPORT.md#market-data-checks).
Ask one question at a time:

| Task | Example question |
| --- | --- |
| Account review | Review my current positions and exposure. Explain any missing data. Do not trade. |
| Indicators | Calculate RSI(14), SMA(20) and EMA(20) for `<YOUR_API_CODE>` M1 using 200 completed candles. Show data quality. Do not trade. |
| Candle chart | Open a `<YOUR_API_CODE>` M5 chart with 200 completed candles. Do not trade. |

[Indicators](indicator-analysis.md) use completed history, not executable quotes.
The [candle chart](candle-charts.md) opens only on the MCP computer while its
process runs; it is not an embedded phone chart or an alert service.
See the [tool catalog](tool-catalog.md) for full workflows.

## Opt in to a demo execution

Demo execution is a separate opt-in: account/market readiness checks and the
selected host's human-approval path must pass before trading is enabled. Follow
[Demo trading](demo-trading.md), not just a successful read-only chat.
Claude Code setup is read-only.

## Human confirmation

Review the exact saved terms in a separate human form for every operation.
For an unclear result, keep the account file and journal and check the original
request. See [approval and recovery](demo-trading.md#human-confirmation).

## Troubleshooting

See [setup troubleshooting](../SUPPORT.md#setup-troubleshooting). Keep credentials
and raw logs out of chat. Development and acceptance checks belong in the
[maintainer guide](maintainer-guide.md), not your first connection.

## Host references

- [Codex MCP configuration](https://developers.openai.com/codex/mcp)
- [Claude Code MCP configuration](https://code.claude.com/docs/en/mcp)
- [Cursor MCP configuration](https://cursor.com/docs/mcp)
