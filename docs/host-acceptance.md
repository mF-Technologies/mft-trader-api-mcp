# Host acceptance

The [setup guides](local-host-setup.md#connect-your-host) cover Codex, Cursor and
Claude Code over Local HTTP. Codex Desktop is the primary release acceptance target.
Trading requires account permission, opt-in and its own human approval verification.

## Host status

Check the release notes for the verified client builds, operating systems and
workflows for that version. Use the [checklist below](#read-only-application-checklist)
to test another client. Record Codex CLI and Desktop separately.

After setup, restart Codex Desktop and open a new chat. The read-only Local HTTP
workflow is supported; trading and approval forms require separate acceptance.

## Read-only application checklist

Use the [Quick Start](../README.md#quick-start) with the supplied installer ZIP.
If you received only a `.whl`, follow [Wheel only (Windows)](package-installation.md#wheel-only-windows).
Use issued demo account settings and a Read API key. A newcomer must not need a
source checkout, editable installation, maintainer scripts or an extra model
API key beyond the host's own sign-in/provider setup.

1. Run the guided setup and fill the selected account file. Verify account
   checks pass and market checks are explicitly skipped without `--contract`.
2. Merge only the generated Local HTTP entry into the existing host file.
   Verify unrelated entries still exist and that the URL matches the running server.
3. Reopen the host with setup's launch command and confirm `mft-trader-api` connects.
4. Ask the account question from the guide. Inspect the tool trace: it should
   call `get_account_snapshot` and explain the result or actionable failure.
5. Choose an exact code from the account's contract list and ask the quote
   question in the same chat, without requiring a terminal rerun. Inspect the
   trace for `get_latest_quote` with that code. Check bid/ask and freshness, or truthful
   unavailable-data reporting. Unavailable authentication or market data does
   not pass the successful account/quote criterion. Test the separate setup
   `--contract` diagnostic too, recording its quote/bar/hours results separately
   from the actual-host chat result.
6. Confirm no preparation/execution call occurred. Record only sanitized
   outcomes; never include credentials, raw account responses or host files.

Repeat per host claimed as verified. An installed host or a server-registration
listing alone is insufficient. Demo trading and approval UI need separate QA.

## Evidence to record

Keep one local acceptance record per host and candidate, with:

- Date, host product and exact build (distinguish CLI from desktop app).
- OS/architecture, Python version, adapter wheel version and SHA-256.
- Installed `mcp` and Price Agent SDK versions.
- Config selector/scope and whether other server entries were preserved.
- Health result, authentication outcome and quote/bar data availability.
- Account/quote tool names, requested contract code, result categories and
  no-mutation outcome; no account identifiers or credential values.
- Actual application coverage and any missing access or deferred checks.

Mark unexercised hosts as **unverified**. A synthetic protocol result can be
recorded alongside a failed host trial, but must not replace it. If a host
cannot load the server because of policy, authentication or runtime access,
record that specific limitation.

Prompt/resource menus vary between hosts. When unavailable, ask for the workflow
in chat using the same tools; see the [tool catalog](tool-catalog.md#workflow-prompts-and-resource).
Do not infer prompt UI or trading approval behavior from tool discovery.

## Human approval acceptance

The adapter requires a separate MCP form on all six `execute_*` tools.
Automated tests exercise real MCP request/response messages against local test
backends. They prove the server gate, not a visible human prompt in an AI host.
Record Codex CLI, Codex Desktop and Claude Code separately.

Use the same pinned candidate for the following checks, with unrelated positions
and orders recorded as a baseline. Perform all discovery and readiness checks
before preparing, so a human can use the original 30-300 second review window.

1. Start a trusted host/build in read-only mode and prove account/quote access.
   Use a demo account for the controlled mutation acceptance session. Live
   configuration support is documented separately and is not proven by demo QA.
2. Prepare one exact demo operation. Verify the server form shows the complete
   account binding, operation, reference/contract, side/amount, every change,
   quote/price source and UTC expiry. Protection includes prior state and the full
   new pair. Neither credentials nor the confirmation token may appear.
3. Decline, then repeat with Cancel and with no reply until expiry, using separate
   preparations. Verify no trading request was sent and those intents cannot be
   reused. A tool error alone does not prove that a visible prompt was shown.
   For expiry, verify the host stops waiting on the displayed form and reports
   that the intent expired with nothing submitted. The adapter revokes the intent
   and sends cancellation for that exact outstanding form; protocol tests alone
   do not establish that the host dismisses its UI. Never approve an expired form
   or retry it to release a stuck host.
4. Verify a model-supplied `approved=true`, chat message, resource text or generic
   Always Allow setting cannot replace a human response. Disable elicitation
   auto-response/model hooks. Test changed terms/account and cross-intent/replayed
   responses with isolated test backends; do not tamper with live journals.
5. For a separately approved demo intent, accept the form before expiry. Verify
   one submission, the original client order ID/reference and bounded reconciliation.
   `UNKNOWN` uses only `get_execution_status`; restart must not resubmit.
6. Prepare and independently approve cleanup of only the test-owned position or
   order. Read back the absence/cancelled state and verify baseline state remains.

Record exact host/build, OS, wheel SHA, configuration scope, actual visible UI,
user decision, intent/expiry matching, sanitized submission counts and recovery
results. Repeat protected entry, position protection, pending lifecycle and close
on the final release candidate. Keep unsupported or unexercised host/channel
writes unavailable; a capability declaration is not proof of human interaction.

The local Telegram and console hosts relay one exact prior human decision through
a matching elicitation response; their bridges have protocol tests, not new
application acceptance. They cannot establish Codex/Claude native UI acceptance.
