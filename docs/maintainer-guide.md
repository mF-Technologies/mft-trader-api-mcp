# Maintainer setup and QA

Traders should use the [installed-package host guide](local-host-setup.md).
This guide requires a source checkout and development tools. Live checks are
separate from CI; protocol tests do not certify an AI host or its approval UI.

<a name="uvx-onboarding"></a>

## Local onboarding

The Windows and Linux installers provide persistent commands for the shared
[Local HTTP server](local-http.md).
The manual Windows wheel route uses `uvx`.
Both installers run the same `trader-api-mcp-setup` wizard.
The [installation guide](package-installation.md) covers the installer bundle
and the manual Windows wheel route.

One installer command prepares uv and managed Python 3.12, then opens guided
setup to create or validate account configuration, select a host, check connectivity
and generate host settings. The first chat should return account state. Users
then choose an exact account contract code and ask for its quote in the same
chat. The setup `--contract` diagnostic is separate from first read-only use;
account/market readiness and host approval QA remain required before trading.
Users should not need Git, a source checkout, a manual Python installation,
a manually created virtual environment or a separate server terminal.
uv manages the Python runtime and isolated package environment.

Implementation and verification boundaries:

- A fixed-version package source with complete dependency resolution, including
  the Price Agent SDK. The public publication source, dependency visibility and
  distribution rights must be confirmed before release.
- Host entries use a loopback URL and the account and access-mode headers.
  The launch command uses the installed package or pinned `uvx` for a wheel.
  The server starts read-only unless the user opts in to trading.
- Installed setup and health commands are available from a new terminal.
  The manual wheel route can run the same commands through `uvx`.
- Persistent account configuration and execution journals outside uv-managed
  environments, so cache removal and package upgrades do not discard recovery state.

See the [onboarding checklist](release-checklist.md#uvx-onboarding-acceptance) for
installer and actual host checks.

## Build installers

Build and verify the wheel first. Generate both installers from that exact wheel.

```text
python scripts/build_installers.py --wheel <built-wheel-path> --bundled-wheel --output-dir <installer-directory>
```

Archive `install.ps1`, `install.sh` and the wheel at the root of
`mft-trader-api-mcp-<version>.zip`. Publish the ZIP alongside its SHA-256
in `SHA256SUMS.txt`. For a standalone installer that downloads the wheel,
use `--wheel-url` with a version-specific HTTPS URL ending in the exact
wheel filename.

Each installer embeds the wheel's SHA-256 and uses the repository's SDK index.
The installer reuses a compatible uv or installs a versioned copy under
`~/.mft-trader-api/uv`. It keeps the verified wheel in
`~/.mft-trader-api/packages`, installs the package with `uv tool install`,
and adds its commands to the user's PATH before opening setup. Codex setup
offers to update its MCP entry. Other hosts use the generated settings.
Reopen the selected client with setup's launch command after saving its configuration.

The Linux launcher requires `sh`, `curl` and standard GNU utilities. Record the
installer and wheel SHA-256, OS and actual client build in the acceptance record.

### Build the npm installer

Use Node.js LTS with npm and build from the same verified wheel as the ZIP.
Start with an empty output directory and pack the generated files:

```sh
python scripts/build_installers.py --wheel <built-wheel-path> --bundled-wheel --npm --output-dir dist/npm-installer
npm pack ./dist/npm-installer --ignore-scripts --pack-destination dist
```

Run `npx ./dist/mf-technologies-trader-api-mcp-<version>.tgz` in a terminal to
exercise that artifact. Use a clean Windows and Linux user environment with
Node.js and no preinstalled uv or Python. Confirm setup opens, the installed CLI
can run from a new terminal, and setup reuses account and client settings when
rerun. Record an actual read-only client check separately.

The npm installer takes its version from `pyproject.toml`. Inspect the tarball
contents and confirm the npm scope and publisher before approving publication.
Verify the published command before updating the public Quick Start.

## Development setup

Use Python 3.12 or newer in a virtual environment:

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\Activate.ps1
$packageIndex = $env:MFT_TRADER_API_PACKAGE_INDEX
if (-not $packageIndex) { throw "Set MFT_TRADER_API_PACKAGE_INDEX to the approved candidate dependency index." }
python -m pip install -e ".[dev]" --extra-index-url $packageIndex
Copy-Item .env.example .env
```

Fill issued account settings in `.env`; keep credentials out of Git and prompts.
Run `trader-api-mcp` for offline stdio checks; it waits for MCP messages, not keyboard
commands. Ordinary hosts supply their own model. Model keys below are needed
only for the optional evaluation harness, not account setup.

## Regression and artifact checks

Use [host acceptance](host-acceptance.md) and the [release checklist](release-checklist.md)
to select setup, stdio, market analysis, AI selection and approval/recovery
checks. Record the source/runtime tested and the boundary between offline checks
and actual host acceptance.

```powershell
python -m pytest
python -m ruff check .
python -m mypy src
```

Follow [package verification](#package-verification)
to build and install the wheel without Git in a clean environment. Generated
host settings are parsed and used to launch stdio with synthetic credentials;
this establishes configuration/protocol behavior, not real host acceptance.
Use the [release checklist](release-checklist.md) to record candidate provenance,
remaining acceptance gates and rollback. A successful package check alone does
not approve distribution.

For protocol discovery and manual inspection:

```powershell
python -m pytest tests/test_mcp_stdio.py
mcp dev scripts/mcp_inspector.py --with-editable .
```

Tests exercise initialization, tool/prompt/resource discovery, prompt retrieval,
policy reading and validation-only calls. Inspector makes manual MCP calls;
it does not establish automatic model selection or human approval behavior.

## Package verification

Install the development extras and build into a new output directory. The
default build makes the wheel from the sdist, checking its build inputs:

```powershell
python -m build --outdir dist/candidate
python scripts/verify_package_installation.py `
  --artifact-dir dist/candidate --report runtime/package-check.json
```

The verifier inspects both archives, creates an isolated temporary environment,
removes Git and inherited credentials from its environment, installs the wheel
and dependencies without cached packages, runs `pip check`, and launches the
installed stdio server with synthetic settings. It checks discovery and that
read-only mode blocks execution even if the account file attempts to enable it.
It also runs the installed template/validation commands and packaged health
logic against synthetic stdio responses. No live account or model request is made.

The local report records artifact hashes, Python/platform, dependency versions,
downloaded source hashes and observed license metadata. These observations do
not approve dependency distribution rights. CI runs the same checks on Windows
and Linux with Python 3.12; a configured CI job is not a passed run. Real host
and other Python/OS support require their own acceptance evidence.
Artifacts include runtime package code, README, build metadata and the adapter's
Apache-2.0 license. Local issues, account files, journals, scripts and private
research are excluded. Complete the [release checklist](release-checklist.md)
before distribution.

### Dependency provenance

The MCP owns its HTTP client, session handling, and tools. The Trader, WebProxy,
and Realtime Chart operations follow the
[Developer Platform OpenAPI specifications](https://github.com/mF-Technologies/Developers-Platform/tree/main/openapi).
The HTTP client, position event parser, and price session were adapted from
the Apache-2.0 [Starter Kit](https://github.com/mF-Technologies/trader-api-client-starter-kit/tree/3b4be7612f0b772c1b5f0a0b575060f46c43df15).

The price session uses `fxserverclientpython==0.1.11` from the documented mFT
package index. Public PyPI supplies the supporting dependencies. The clean
installation probe checks that the MCP can start with these dependencies.
Keep SDK debug logs and raw structured records private. They can contain a
credential-bearing WebSocket URI even when the formatted INFO message omits it.

## Read-only preflight and smoke test

Start with the installed `trader-api-mcp-health` command in the
[host guide](local-host-setup.md#check-the-connection). The older script entry is:

```powershell
$env:MCP_HEALTH_CONTRACT = "USDJPY"
.\.venv\Scripts\python.exe scripts\manual_mcp_health_check.py
```

Use that exact contract only if available to your demo account. Checks include
account state, contract settings, current quote, completed bars, trading hours,
positions and working orders. No preparation or execution tool is called.
Stale/unavailable data is a warning, not proof of a closed market or permission
to trade. Authentication, transport and response-shape failures are errors.

After preflight, the smoke test checks account state, contract settings, quote
and `prepare_market_order`; it never executes or prints raw credentials:

```powershell
$env:MCP_SMOKE_CONTRACT = "USDJPY"
.\.venv\Scripts\python.exe scripts\manual_mcp_host_smoke.py
```

## Machine-readable reference

From the repository root, with the development environment installed, run:

```sh
python scripts/export_mcp_catalog.py
```

The JSON includes the server version, tool descriptions, input and output
schemas, annotations, prompt arguments, and resource metadata. The export uses
synthetic settings and lists registrations offline. Check
[permissions](authorization.md) and [host status](host-acceptance.md#host-status)
for availability in an actual session.
Use `--output <file>` to save the same JSON for the Developer Platform.

## Model tool selection

An actual host should select read tools for account questions, stop at a
`prepare_*` tool for a trade request, and execute only after explicit approval.
Record real-host results using the [acceptance checklist](host-acceptance.md).

The optional Responses API harness uses `MCP_AI_WIRE_API=responses`,
`MCP_AI_MODEL`, `MCP_AI_BASE_URL`, `MCP_AI_REASONING_EFFORT` and `OPENAI_API_KEY`
in local `.env`:

```powershell
.\.venv\Scripts\python.exe scripts\manual_ai_tool_selection.py
.\.venv\Scripts\python.exe scripts\evaluate_ai_tool_selection.py
```

Before using a model or an API key, validate the golden cases against the local
tool and prompt catalog:

```powershell
python scripts/validate_ai_tool_eval_cases.py --json
```

This check starts the local server with trading disabled and makes no model,
account or trading request. It catches stale tool names, stale workflow prompts
and accidental `execute_*` cases. A PASS validates the evaluation contract; it
does not claim that a model selected the right tool.

The configured base URL gets `/responses` or `/chat/completions` appended
according to the wire API. The golden evaluation checks tool order and
key arguments across account, market, chart, history and preparation requests.
It disables trading, never executes and uses a temporary intent journal.
PASS/FAIL and aggregate scores measure selection, not backend acceptance or
the accuracy of every final sentence. Pending cases use example prices; real
preparation still requires a fresh quote and a valid relative entry price.

For a focused rerun, set `MCP_AI_EVAL_CASE_IDS` to comma-separated IDs such as
`prepare-buy-limit,prepare-sell-stop`. `workflow-*` cases retrieve registered
prompts and embedded policy, use Responses continuation, and require a
completed nonempty final reply without further calls. Approval tokens are
removed before results reach the evaluation model. Unavailable quotes can
correctly stop a trade plan without passing its complete preparation sequence.

`technical-indicators` and `multi-series-crossover` require `analyze_indicators`
with completed-history parameters, forward its structured result to the model,
and require a completed nonempty summary without extra calls. These cases need
Responses continuation. Their offline regression tests use synthetic history
and model replies; they do not establish actual model or host acceptance.

Workflow examples use `USDJPY` and amount `100000`; explicitly set
`MCP_AI_EVAL_WORKFLOW_CONTRACT` and `MCP_AI_EVAL_WORKFLOW_AMOUNT` if your account
differs. There is no symbol fallback. Recovery evaluation checks a missing
test intent in a temporary journal; regression tests cover restart recovery
with an existing intent.

## Demo pending-order lifecycle

`manual_pending_order_lifecycle.py` is a legacy batch QA client. Its `--execute`
flag is not exact-intent human consent, so the new server blocks its mutations
because it has no human elicitation callback. Use a verified human-operated host
for pending lifecycle acceptance; retain the script's offline regression tests.
Do not work around the gate by adding a blanket accept callback. An `EXECUTED`
submission does not mean a pending order filled.

Unresolved submissions stop further orders. Retain ownership and reconcile
before rerunning. Rejection checks verify the expected error and no recorded
execution; unexpected executions are tracked for cleanup. Conflicting
working/cancelled records need manual review. Missing references and HTTP 202
are covered by mocked regressions; live QA need not produce these responses.
See the [pending workflow](execution-reference.md#pending-order-creation).

In the human-operated host, test BUY LIMIT, SELL LIMIT, BUY STOP and SELL STOP
separately. Select prices that remain pending and the account's minimum valid
contract-unit amount. Save unrelated account/order references as a baseline.
For each case, prepare and independently approve creation, one edit and
cancellation. Verify entry, amount, expiry, TP/SL and original identity after
each write; a 200 receipt alone is insufficient. If an order fills, stop this
case and review the resulting position; never cancel a substitute reference.
After `UNKNOWN`, check only the original intent until resolved. Report a valid
edit returning 500 as failed backend acceptance with sanitized request fields,
status and original correlation. Offline concurrency/error tests do not replace
these four demo cases or prove that a native review form was displayed.

## Round-trip acceptance QA

Run the offline controller checks first. No `.env`, model, or trading service is used:

```powershell
.\.venv\Scripts\python.exe scripts\acceptance_runner.py
```

The fixture suite covers entry, session restart, journal recovery, cleanup,
missing cleanup references, rejection, expiry, unavailable results and stale quotes.
Its overall `PASS` means each scenario matched its expected outcome; intentional
failure scenarios still show `FAIL`. Fixture restart tests simulate journal recovery
at the MCP boundary; they do not start the real MCP server.

For a separately authorized demo round-trip, supply an exact API contract code and
an allowed amount in contract units. The selected file must enable demo trading and
confirmation. This example uses `USDJPY`; use a code actually returned for your account.

```powershell
.\.venv\Scripts\python.exe scripts\acceptance_runner.py `
  --demo --execute --env-file .env --contract USDJPY --amount 1000
```

The runner shows each complete prepared intent, including the embedded quote
and every change, without its confirmation token. Type
`CONFIRM` separately for entry and cleanup; anything else declines the operation.
The trusted console bridge relays only that identical human-approved intent to
the MCP form, once and before its original expiry; no additional prompt is needed.
It checks expiry again after the prompt, restarts the real stdio server using the
same QA journal, and closes only the position confirmed as belonging to this run.
Cancelling a confirmation stops its input reader without requiring Enter.
An existing position or working order in the selected contract blocks the test.
Do not trade that contract manually during the test; separate reads are not atomic.

Ambiguous results trigger bounded read-only reconciliation, never another write.
Failures, declines and interruptions retain the journal; no automatic shutdown
cleanup occurs. `position` is the last read-back observation (`PRESENT`, `ABSENT`
or `UNKNOWN`), not proof that an ambiguous submission failed. An unresolved entry
without a reliable reference requires journal/account review before any cleanup.
If account binding changes or execution status requires manual review, the runner
keeps `position=UNKNOWN` and stops further reads and writes for that intent.

Reports and journals are retained under a new `runtime/acceptance-*` directory,
with the latest report at `runtime/acceptance-report.json`. Reports contain stage
results and the next action; keep journals private. The selected `.env` and its
existing execution journal are unchanged. Do not restart an unresolved test as a
new round-trip: review the original intent and retained journal first.
`--output` must name a new JSON file or a report generated by this runner; other
existing files, the selected config and its journal are protected from replacement.

Console confirmation is not native-host approval. Both `native_host_approval` and
`ai_tool_selection` remain `UNVERIFIED`; validate them separately with a real AI host.
For a custom host, connect `ReviewedIntentConsent` only after that host verifies an exact
human decision, never from model text or arguments. These callbacks are trusted
host code, not proof of a visible Codex/Claude approval UI.

For `UNKNOWN`, follow `next_safe_action` and check the same intent using
`get_execution_status`; do not create a replacement trade. Results include
confirmation evidence and latest read-back time. See
[execution reconciliation](tool-catalog.md#normalized-execution-states).

Intents bind the exact request to the local account configuration. Changing
API key, username, trade key or URLs invalidates old approvals.
Account type is unverified; account settings must explicitly set
`TRADER_MCP_CONFIRM_UNVERIFIED_ACCOUNT=true` before trading. Manual demo QA requires independent account confirmation
and `MCP_QA_CONFIRMED_DEMO=true`; the flag is an operator assertion, not backend proof.
Legacy unbound journals require manual review and must be retained until
unresolved trades are checked. This fingerprint is not a verified backend
account ID. See [account binding](execution-reference.md#approval-and-account-binding).
