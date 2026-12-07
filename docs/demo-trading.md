# Demo trading

Start with the [read-only Quick Start](local-host-setup.md). Use a demo account,
a Read and Trade API key, and a trusted human-operated host whose exact approval
path has passed [demo QA](host-acceptance.md#human-approval-acceptance). Claude Code
setup is read-only.

## Enable demo preparation

Set these values in the same local account `.env`:

```text
TRADER_MCP_ENABLE_TRADING=true
TRADER_MCP_CONFIRM_UNVERIFIED_ACCOUNT=true
TRADER_MCP_REQUIRE_CONFIRMATION=true
```

Set the account confirmation only after independently checking the intended account.
MCP cannot verify whether the account is demo or live.

Follow [Local HTTP trading setup](local-http.md#trading-and-account-changes) to
enable trading for your verified client. Each operation still requires review
and acceptance of its exact terms.

After discovering an exact contract and checking its permitted amount and fresh
quote, ask (replace both placeholders with the values you verified):

> Prepare a demo BUY of `<VALID_AMOUNT_IN_CONTRACT_UNITS>` of `<YOUR_API_CODE>`. Show the complete terms and stop before execution. Do not submit a trade.

Preparation does not submit a trade. `amount` is contract units, not lots.
Entry, later edits and cleanup each require their own approval; an entry approval
does not authorize an automatic round trip.

## Market order workflow

Use `submit_order` for a new market, limit or stop order. The examples use
illustrative values. Check your account's exact API contract code, permitted
amount in contract units and fresh quote before preparing a demo order.

1. Preview the proposed market order.

   ```json
   {"request":{"action":"preview","order_type":"MARKET","contract":"USDJPY","side":"BUY","amount":1000}}
   ```

2. Review the saved terms. Use the preview's `client_order_id` to open the
   human approval form on the same tool.

   ```json
   {"request":{"action":"submit","client_order_id":123456789}}
   ```

3. Review and accept the form before expiry to send the saved request. For
   `UNKNOWN`, use `get_execution_status` with the original `client_order_id`.

## Pending orders

For `LIMIT` or `STOP`, include `price` in the preview and use the same approval
flow. `EXECUTED` confirms submission of the pending order. Check for fills with
`get_order_detail`. See [order parameters and read-back](execution-reference.md#pending-order-creation).

To edit, cancel, close or set protection, use the corresponding
[trading tool](tool-catalog.md#trading-workflow). Preview and approve each
operation separately.

## Human confirmation

`action=submit` on a trading tool and each legacy `execute_*` call open an
MCP **form elicitation** dialog containing the
server's saved account/environment, operation, contract/reference, amount, side,
every change, prior protection and the full new pair when applicable, embedded
quote, price source and absolute UTC expiry. The account binding describes local
credential configuration, not independently verified backend account identity.
The account type is unverified; independently confirm the intended account before approving.
The embedded quote is not a guaranteed fill price.

Review the terms, explicitly select the approval field and accept. Decline/cancel
submits nothing and revokes that unsubmitted request. For an `execute_*` tool,
`approved=true` requests the dialog. Use the form to approve the trade.
No credentials or confirmation tokens are requested in the form.

Preparation expires after 30-300 seconds (120 by default), including review time.
The server does not extend it or reuse a late decision. Complete discovery before
preparing. An expired, unsubmitted operation needs a fresh preparation and review;
a submitted or `UNKNOWN` intent must instead follow recovery below.

Codex must allow elicitation to reach a person. Policy rejection blocks execution;
the adapter does not change host policy. Keep the generated 360-second Codex
trading-tool timeout; the original intent expiry still applies. Disable generic
elicitation auto-accept/model hooks. Other host/channel builds remain read-only
until their exact human review path is verified.

The client is a trust boundary: MCP cannot prove an arbitrary client showed a
dialog rather than fabricating acceptance. Use a trusted human-operated host;
this is not backend user authentication. See [host acceptance](host-acceptance.md)
for the per-host/build/candidate checks.

## Unclear results and recovery

Preserve the same account settings and execution journal after an unclear result
or restart. Use `get_execution_status` with the original `client_order_id`
for orders, edits, position closes and protection changes. Use the original
`intent_id` for cancellation or a legacy two-tool workflow.
Keep checking the original result when a response or reference is missing.
`UNKNOWN` is not failure. Follow the returned `next_safe_action` and retain the
journal until resolved. See [execution states](tool-catalog.md#normalized-execution-states).

Official host behavior: [Codex elicitation](https://learn.chatgpt.com/docs/app-server),
[Codex policy](https://learn.chatgpt.com/docs/config-file/config-reference),
[Claude Code elicitation](https://code.claude.com/docs/en/mcp#respond-to-mcp-elicitation-requests).
