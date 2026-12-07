# Account and activity review

Ask **"Review my current account, including positions and order groups. Do not
trade."** The `review_account` prompt calls `get_account_review` once. For
grouped contract exposure, use `get_risk_summary` instead. These reads do not
subscribe to prices, create an intent or modify the account.

## Current state

`get_account_review(limit=50)` reads FxServer `accountBalance` and WebProxy
`getPositionToday` / `getOrderToday` afresh. Each collection returns up to 100
records; balance/margin metrics preserve zero and negative reported values.
The three reads have separate local start/end times, not an atomic account
timestamp. Backend freshness and per-field monetary currency remain unknown;
reported settle/display currencies are context, not conversion instructions.

- `COMPLETE`: validated, untruncated **returned collection**. An explicit empty
  array is distinguishable from a missing group or a failed request.
- `PARTIAL`: invalid/conflicting records, current-state duplicates or output
  omissions. Retained records are useful, but absence cannot be inferred.
- `UNAVAILABLE`: missing/malformed collection or source failure. This is not
  an empty account. Other available sections are retained.

`sources.status` describes request/envelope availability, not record validation;
also inspect each collection's status and counts. `received_count` is the
upstream array length, `invalid_count` counts inspected malformed rows or rows
with invalid/missing projected fields (including conflicting identities),
`duplicate_count` counts removed exact projected duplicates, and `omitted_count`
counts valid unique rows beyond the output cap plus uninspected rows beyond
the 1000-row scan cap. These counts overlap and are not additive categories.
At most 1000 rows per source collection are inspected, preserving API order.

After a manual terminal close/edit/cancel, call again rather than reuse an old
review. An event may prompt this refresh but is not proof of execution. For an
ambiguous submitted operation, check the **original** MCP execution intent.
Missing summary SL/TP fields do not establish that protection is absent.

## Dated activity

Ask **"Review executed orders and liquidations from 2026-10-01 to 2026-10-07,
settle currency basis, at most 20 records per source. Explain missing coverage.
Do not trade."** This maps to:

```json
{
  "request": {
    "begin_date": "2026-10-01",
    "end_date": "2026-10-07",
    "currency": "settle",
    "limit": 20
  }
}
```

`review_activity` sends one GET each to WebProxy `executedOrder` and
`liquidation`, with only published `beginDate`, `endDate`, `currency` parameters.
The adapter accepts 1-31 inclusive calendar days and 1-100 output records per
source. These are local bounds, **not** backend page/count parameters. Dates
are forwarded as report dates; timezone and inclusion semantics are unreported.
No implicit "today", next page, date splitting, sorting or adapter polling is
invented. Existing transport authentication-refresh behavior remains in force.

The published API has no cursor/page, total or completeness indicator.
`range_completeness` is therefore always `UNKNOWN`, even if a source returns a
valid empty array. `COMPLETE` still describes only its returned array. Limits
bound model output and inspection, not the upstream HTTP response size.

Only published bounded scalar fields are projected. Exact projected duplicates
are removed within each source; conflicting records remain visible and mark
the collection partial. Executed orders and liquidations remain separate.
Missing or invalid required projected history fields also mark records partial,
while retaining their usable fields. Required liquidation `tpRate` / `slRate`
may explicitly be null; an absent field is not the same as a reported null.

P&L, fees and net-P&L **range totals are unavailable**, not zero. Records retain
reported `PL`, `commission`, `floatInterest` and per-lot `storage` when valid.
Do not multiply storage without authoritative lot/conversion rules, add both
sources' commissions, infer fee signs/netting, or guess currency codes from
`currency=settle/display`. Complete range coverage and monetary semantics are
not established. Useful records remain available without fabricated totals.

The existing raw `get_account_snapshot`, `get_order_history` and
`get_deal_history` tools remain compatible. They do not provide the bounded
review metadata above; prefer the review tools for account/activity summaries.
The [public reference](https://mf-technologies.github.io/Developers-Platform/docs/web-proxy/openapi)
owns upstream field and query definitions.
