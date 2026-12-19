# Changelog

## 0.1.4

- Add actionable MCP error categories and recovery guidance.
- Route order and chart lookup failures to the correct MCP tools without blind fallback.
- Keep the public MCP catalog aligned with the current release.

## 0.1.3

- Persist the Local HTTP port and reuse it across server management commands.
- Improve setup labels, Codex Desktop configuration and Windows background startup.
- Clarify the public Local HTTP setup and server-management guides.

## 0.1.2

- Normalize unset pending-order protection sentinels so orders without
  take-profit or stop-loss protection can be edited or cancelled.

## 0.1.1

- Read-only launch starts or reuses the local server. Use
  `trader-api-mcp-http doctor` to check the server and account connection.
- The installer no longer downloads the Trader API Client Starter Kit.
- Updated the Price Agent SDK to 0.1.11. Standard WebSocket connection
  messages omit URL credentials and query strings at INFO level.

## 0.1.0

- Local HTTP MCP server with account, quote, chart, history and market-status tools.
- Read-only defaults and account-bound preparation, approval and reconciliation
  for demo market trades and opening Limit/Stop pending orders.
- Guided Windows and Linux installers with Local HTTP setup for Codex, Cursor
  and Claude Code. The installed commands cover setup, health checks and server
  management.
- Git-free installation checks on the built wheel and source distribution,
  including dependency provenance and observed license metadata.
- Apache-2.0 license for this adapter, with support, security and rollback guides.

See [host acceptance](docs/host-acceptance.md) for verification scope and
[installation](docs/package-installation.md) for release downloads.
