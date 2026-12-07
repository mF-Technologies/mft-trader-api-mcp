# Authorization and permissions

## Connect a local host

Create a scoped API key in Trading Terminal's API Key Management. Start with
Read permission. The local MCP server reads the issued settings from your
account file. The generated client entry uses a loopback URL and request
headers. The launch command supplies the local bearer token to the client.
Keep credentials out of chat.
Follow [Connect your host](local-host-setup.md#connect-your-host) for setup.

## Enable trading on a supported host

Trading requires account-side Read and Trade permission, local opt-in, and a
human-operated approval form for the exact operation. Follow the
[demo trading guide](demo-trading.md) and check
[host acceptance](host-acceptance.md#host-status) before enabling it.

The prepared intent is bound to its terms and the local credential context.
Confirm the intended trading account independently. Each create, edit, cancel,
protection change, and liquidation has its own approval. When execution returns
`UNKNOWN`, retain its journal and use `get_execution_status` with the original
`client_order_id` returned by the preview of an order, edit, close or protection
change. Use the original `intent_id` for cancellation or a legacy two-tool
workflow. Follow
[the market order workflow](demo-trading.md#market-order-workflow) for preview
and approval.

## Remove access

Disable or remove the MCP entry in your host to disconnect it. Revoke the issued
key in API Key Management if you want to withdraw backend access. Keep the
original execution journal for unresolved trades and reconcile those trades
with the account before making further changes.

Hosted MCP with browser-based OAuth is planned as a separate deployment.
This setup uses a local MCP process and an API key issued to your account.
