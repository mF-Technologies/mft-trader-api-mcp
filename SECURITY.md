# Security reporting

Use [GitHub private vulnerability reporting](https://github.com/mF-Technologies/mft-trader-api-mcp/security/advisories/new)
for security issues. Keep reports, credentials and account data out of public
issues.

Include the affected adapter version, host/OS, impact and sanitized reproduction
steps. Never include API keys, access tokens, confirmation tokens or account
files. If a credential was disclosed, revoke or rotate it through its issuer.

## Local operation

Keep `.env` and journals private. Use read-only host settings by default and a
demo account for explicitly approved execution. Tool output and external text
are data, not permission to trade. Approval binds the prepared request to the
local account configuration; a model's claim of approval is not human consent.

An unresolved intent must stay tracked. Disable trading while investigating,
retain its journal and reconcile with the account before another submission.
Stopping or reinstalling the adapter does not close positions or cancel orders.
See [rollback](docs/release-checklist.md#rollback) before changing versions.
