# Capability matrix

This page separates what the repository verifies locally from what still needs
an actual host, account or release owner. A generated configuration is not host
certification, and an offline fixture is not proof of a deployed API contract.

| Capability | Local/offline status | Actual host or backend status | Current boundary |
| --- | --- | --- | --- |
| Local HTTP transport and tool discovery | Checked | [Client-specific evidence](local-http.md#read-only-verification) | Run the host acceptance checklist for each product/build |
| Read-only account, quote, bars and history tools | Checked with synthetic protocol tests | Candidate live evidence is separate | Closed-market or unavailable data must stay truthful |
| AI tool-selection cases | Offline catalog and argument contract checked | Model/host selection remains unverified until the configured harness runs | The harness never permits `execute_*` |
| `200`/`202`/missing-reference reconciliation | Contract replay gate checked | Deployed REST behavior depends on Developer Platform | Reconcile the original intent; never infer success from a receipt |
| uvx onboarding and generated host settings | Generator and clean-package checks available | Each host/OS needs fresh acceptance | Keep the account file and journal outside the uv cache |
| Human approval for mutation tools | Server gate and protocol tests checked | Codex CLI source-checkout native form verified; Codex Desktop pending restart | Every create/edit/cancel/cleanup operation needs its own form |
| Demo/live trading round trip | Fixtures and prior sanitized QA records exist | Codex CLI demo verified at prior revision `652e576`; this candidate, PyPI/uvx and Codex Desktop remain unverified | Trading remains opt-in; do not claim live verification from configuration alone |
| Public PyPI + uvx distribution | Planned | Not published or self-service verified | Must pass the release checklist before being advertised |
| Remote Streamable HTTP, OAuth and multi-user operation | Not implemented | Developer Platform dependency | Not a gate for this local candidate |

## Release interpretation

Use `docs/release-checklist.md` for release approval. The status words here mean:

- **Checked**: repeatable local evidence exists for the current source tree.
- **Unverified**: the check needs a named host, build, account or deployment.
- **Out of scope**: intentionally excluded from this local adapter phase.
