# Release Local HTTP MCP

This checklist prepares a candidate; it does not authorize publication. Keep
account-specific QA records and the release verdict outside public Git history.

## Release scope

- Distribute Local HTTP MCP through the versioned Windows and Linux installer ZIP.
- Keep read-only access as the default. Account type is unverified; trading
  requires explicit opt-in, backend permission and exact human approval.
- List the tested host, operating system and workflow in the release notes.
- Live support may be documented as configuration capability, while verified
  trading claims remain scoped to the accepted host, account and candidate.

## GitHub Releases

Build the [installer ZIP](maintainer-guide.md#build-installers) from the verified
wheel. Attach it and `SHA256SUMS.txt` to the GitHub Release with a version tag
matching `pyproject.toml`. Link the installation steps and list the tested
platforms in the release notes.

## Python package publication

The package currently pins the Starter Kit through a GitHub archive URL in
`pyproject.toml`. Before using a public index, use a versioned, index-resolvable
dependency chain for the Starter Kit and Price Agent SDK. Verify installation in
a clean environment using the indexes documented for the release. See the
[Python Packaging guide on direct references](https://packaging.python.org/en/latest/specifications/version-specifiers/#direct-references).

The repository workflow at `.github/workflows/publish.yml` owns package
publication. It builds the wheel and source distribution once, checks both
artifacts with Twine, and publishes that same artifact set to the selected
index. Select `testpypi` and run it from `main` for TestPyPI. For PyPI,
select `pypi` and run it from the matching `v<project-version>` tag.

Configure two GitHub environments and Trusted Publishers before using the
workflow:

- `testpypi` trusts `mF-Technologies/mft-trader-api-mcp` and this workflow file,
  publishing to `https://test.pypi.org/legacy/`.
- `pypi` trusts the same repository and workflow, publishing to PyPI.

Use OIDC Trusted Publishing rather than storing a long-lived PyPI token. The
environment protection rule for `pypi` must require manual approval. A
successful workflow run is not a clean-user installation acceptance; retain
that check below separately.

## Candidate evidence

Record the candidate version, exact source commit, clean working-tree state,
wheel and sdist SHA-256, build commands, OS/Python versions and dependency
download hashes. If built from uncommitted changes, label it a working-tree
candidate and rebuild after the final commit. Match all acceptance records to
the tested artifact; older evidence is context, not proof for a new build.

Use [package verification](package-installation.md#maintainer-verification).
The JSON report lists observed dependency license metadata. Missing metadata
means review is required; metadata is not a distribution-rights approval.
Apache-2.0 applies to this adapter, not automatically to the Price Agent SDK or
other separately installed dependencies. Resolve the SDK's distribution terms
with its owner before approving distribution. Retain required third-party
licenses/notices when preparing a distributable bundle.

## Acceptance and decision

- [ ] Approve dependency distribution rights and required notices.
- [ ] Pass regression, lint, type, build and clean-install checks on the exact
  candidate. Link required CI runs for its final source commit.
- [ ] Complete [actual host acceptance](host-acceptance.md) for each host/OS
  combination being claimed. Record read-only and trading coverage separately.
- [ ] Before declaring trading support for a host, verify its native review
  form, a controlled demo round trip, reconciliation, cleanup, decline and expiry.
- [ ] Have a fresh tester follow the supplied guides without maintainer help
  and reach account/quote answers. Record time, friction and interventions.
- [ ] Review artifact contents, repository history, docs, configs and any QA
  attachments for credentials, account data and internal planning. Use sanitized
  evidence; never add live account/model calls to CI.
- [ ] Confirm a named release approver, publication owner, support owner and
  security owner. Enable and verify private vulnerability reporting. Confirm the
  user guides, [support](../SUPPORT.md) and [security](../SECURITY.md) entry points.
- [ ] Record a **ready / not ready** verdict with the date, named reviewers,
  evidence links and blockers. Incomplete gates remain visible.
- [ ] Obtain explicit delivery approval before changing repository visibility,
  tagging or uploading artifacts. Verify the resulting remote version and
  artifact hashes; an upload is not proof of approval or acceptance.

No missing gate becomes a pass because another test succeeded. A read-only
candidate may have a narrower verdict, but must not claim full trading readiness.

<a name="uvx-onboarding-acceptance"></a>

## Local onboarding acceptance

These checks apply to the [local onboarding paths](maintainer-guide.md#uvx-onboarding).
The Quick Start describes installation testing, not publication or host certification.

- [ ] Confirm the package publication source and test fixed-version resolution
  with public dependencies and the Price Agent SDK.
- [ ] On clean Windows and Linux environments, start with the one-command
  installer and reach a read-only account answer in an actual AI client.
  Start without uv, Python or Git on PATH. Record the installer and wheel hashes,
  exact command, OS and client build.
- [ ] Verify rerun with existing uv and an incomplete account template.
  Verify that an invalid wheel hash stops setup before the wizard starts.
- [ ] Verify Codex, Claude Code and Cursor launch the generated command and
  return account state and quote freshness. Record each host separately; a closed
  market must produce an accurate unavailable/stale result, not a fresh-quote pass.
- [ ] Verify read-only defaults, existing-config preservation and clear errors
  for missing uv, invalid account settings and installation/connection failures.
- [ ] Verify commands are available in a new terminal after installation.
  Check restart, cache removal and package-version changes preserve the account
  file and unresolved execution journal outside the uv cache and tool environment.
  Confirm the installer generates a command for the installed Python environment
  and manual wheel setup generates a pinned uvx command.
- [ ] Have a fresh tester complete setup and the first read-only queries using
  only the Quick Start; record any maintainer intervention.

## Self-service installation handoff

The [package entry](package-installation.md) points to GitHub Releases.

- [ ] For npm, build the [installer tarball](maintainer-guide.md#build-the-npm-installer)
  from the same verified wheel as the ZIP. Verify the Windows and Linux
  tarball flows and confirm the organization scope and publisher. After
  publication, verify the registry command before making it the Quick Start.
- [ ] Publish the versioned installer ZIP and checksum with a fixed
  version, artifact SHA-256 and source revision. Do not overwrite released bytes
  under the same version. Resolve SDK distribution rights before publication.
- [ ] Before documenting PyPI installation, verify fixed-version `uvx`
  installation from a clean user environment.
- [ ] Verify fixed-version installation and all dependency resolution from a
  clean user environment, using only the published instructions and approved
  indexes. Record the exact command and artifact tested, not a source checkout.
- [ ] Update the package entry and Quick Start with that observed route and
  command; retain a single installation recipe rather than duplicate commands
  in the README or another website. No `latest` or unpublished install command.
- [ ] Identify the release scope (read-only or separately verified demo/live
  trading) in the release notes and list the tested host, OS and artifact.
  Configuration support alone is not live-trading acceptance.
- [ ] After explicit publication approval, verify the remote version/hash and
  have a new tester reach an account answer and fresh quote without the
  maintainer supplying missing files or configuration steps.

## Rollback

1. Close the connected AI clients and stop the shared server with
   `trader-api-mcp-http stop`. Use the original account file and port by
   retaining any `--env-file` and `--port` options. Wait for the command to
   confirm shutdown before changing versions. For a temporary wheel install,
   follow [server controls](local-http.md#manage-the-server). Existing positions,
   orders and executions remain in the account.
2. Back up the account file and execution journal privately. Keep a record of
   the installed version and unresolved intents. Do not reset or delete the journal.
3. Set `TRADER_MCP_ENABLE_TRADING=false` and keep confirmation required. Do not
   change the account identity to work around an unresolved intent.
4. Obtain the previous approved wheel and verify its hash. Install it in a
   separate virtual environment. Preserve the original environment.
5. Confirm journal compatibility with the maintainer before opening the old
   journal with another version. If incompatible, retain it untouched and use
   read-only account inspection/manual reconciliation. Do not automatically
   resume trading, rewrite the journal or generate replacement orders.
6. Follow the previous version's setup instructions to regenerate the client
   entry using the existing account file. Run read-only health and host
   discovery. Re-enable trading only after unresolved state is reconciled and
   a new explicit approval is obtained.
