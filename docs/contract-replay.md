# Contract replay gate

The adapter already has focused regression tests for ambiguous REST responses.
This gate groups those tests so a Developer Platform contract change can be
replayed without a live account or a model request:

```powershell
python -m pytest -m contract_replay
```

The matrix checks the adapter's interpretation of these response shapes:

| API contract | Covered response | Required evidence |
| --- | --- | --- |
| `POST /addDeal` | `200` with or without a reference, `202 HEDGE` with populated or empty `ref[]`, empty or invalid body | A matching account position and original client ID; no second write |
| `POST /addDeal` (netting) | `200` with `netting: true` and `liquidateRef` | Preserve the liquidation receipt across restart. Return `MANUAL_REVIEW` when the request included protection. |
| `POST /liquidate` | `200` with or without `liqRef`, `202 HEDGE` with populated or empty `ref[]`, empty body | A matching position reduction and liquidation client ID; otherwise `UNKNOWN` |
| `POST /addOrder` | `200` or `202` with missing, delayed or foreign reference | A matching working, executed or cancelled order read-back |
| `POST /editOrder` | `200`, `202`, foreign reference and transport `500` | All requested and preserved terms plus original order identity |
| `POST /cancelOrder` | Empty HTTP 200, HTTP 202, HTTP 404 or transport ambiguity | HTTP 200 confirms cancellation. For ambiguous results, check the original order reference and retain `UNKNOWN` until a matching cancelled record is found. |

For placement, liquidation and edits, a missing execution reference or ambiguous
response enters bounded reconciliation. A failed or ambiguous read never
authorizes a resubmission. This gate verifies adapter behavior against fixtures.

## After a Developer Platform fix

Run the focused gate first, then the normal repository checks:

```powershell
python -m pytest -m contract_replay
python -m pytest
python -m ruff check .
python -m mypy src
```

Attach sanitized request/response fixtures or a server-side trace when a live
contract differs. Never add account credentials, tokens, raw account data or a
live trading call to this repository.
