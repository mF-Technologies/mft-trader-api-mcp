# Contributing

Thanks for helping improve the Trader API MCP adapter.

## Before opening a change

- Read the relevant guide under `docs/` before changing a supported workflow.
- Keep credentials, account files, execution journals and raw host transcripts
  out of GitHub issues, pull requests and test fixtures.
- Do not use a live account for automated tests. Trading changes need a separate
  acceptance record and explicit human approval.
- Keep changes focused and update the owning documentation when a tool contract,
  host configuration or release claim changes.

## Local checks

```powershell
python -m pytest
python -m ruff check .
python -m mypy src
```

For package changes, also run the build and clean-install checks in the
[maintainer guide](docs/maintainer-guide.md#package-verification). Offline tests
do not certify an AI host, a backend deployment or a visible approval form.

## Pull requests

Describe the user-visible behavior, the affected tool or document, and the
verification performed. Keep public examples synthetic and sanitized. Security
reports must follow [SECURITY.md](SECURITY.md), not a public pull request.
