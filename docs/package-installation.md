# Get the package

## npm installer

The npm installer is pending publication. If you already have an installer ZIP,
follow the steps below.

The npm installer requires [Node.js LTS](https://nodejs.org/en/download) on
Windows or Linux. After installing Node.js, open a new terminal and run
`npx --version` to check that it is available.

## Installer bundle (Windows and Linux)

Open [GitHub Releases](https://github.com/mF-Technologies/mft-trader-api-mcp/releases)
and select a published version. Download the installer ZIP and
`SHA256SUMS.txt` from the same release. Check the ZIP with
`Get-FileHash` on Windows or `sha256sum` on Linux and compare the result
with the published checksum before extracting. Run the command for your OS
in the [Quick Start](../README.md#quick-start).

On Windows, the installer uses PowerShell and `curl.exe`. On Linux, it uses
`sh`, `curl` and standard GNU utilities. The ZIP includes the wheel. The
installer needs network access to prepare uv, Python 3.12 and dependencies.

## Wheel only (Windows)

Maintainers can use this procedure to verify a standalone wheel.

1. [Install uv](https://docs.astral.sh/uv/getting-started/installation/), then open
   a new terminal and run `uvx --version`.
2. Check the wheel's SHA-256 and source revision against the build record.
   Keep the wheel in a permanent folder outside uv's cache and run
   `Get-FileHash .\mft_trader_api_mcp-0.1.0-py3-none-any.whl -Algorithm SHA256`
   from that folder. Continue only if the hash matches.
3. Run setup from the same folder.

   ```powershell
   uvx --no-config --no-env-file --managed-python --python 3.12 `
     --index https://mf-technologies.github.io/Python-package-repositories/simple/ `
     --default-index https://pypi.org/simple `
     --from .\mft_trader_api_mcp-0.1.0-py3-none-any.whl trader-api-mcp-setup --launcher uvx
   ```

Follow the [client configuration guide](local-host-setup.md#fill-account-settings)
when setup starts.

## Maintainer verification

Build, dependency provenance and installation checks are in the
[maintainer guide](maintainer-guide.md#package-verification). Complete the
[release checklist](release-checklist.md) before distribution. Its
[self-service handoff](release-checklist.md#self-service-installation-handoff)
covers asset checks and a fresh install from the published URL.
