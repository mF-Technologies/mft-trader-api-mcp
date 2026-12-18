# Execution reference

Use [Demo Trading](demo-trading.md) for the recommended preview and approval
flow. This page describes the detailed order, protection, and recovery behavior.

## Market entry with optional protection

For market orders, `submit_order` accepts optional `take_profit_price`, `stop_loss_price`,
`take_profit_good_till`, and `stop_loss_good_till`. Prices are finite positive
absolute prices, not pips or offsets. Policies use `0=Friday`, `1=Cancel`, and
`2=Day End`, following the backend session calendar. Each policy requires its
price. When a price is supplied without a policy, the adapter explicitly chooses
`1=Cancel` and includes it in the approval; this is an adapter default, not an
assumed server default. `ttl_seconds` controls approval lifetime (30-300 seconds),
not protective-order expiry. `prepare_trade_plan` accepts the same optional
fields as strings and forwards the validated values to the preparation tool.

Preparation checks contract quantity rules and a fresh account-specific quote.
BUY TP must be above ask and SL below bid; SELL TP must be below bid and SL above
ask. Protected execution rechecks a fresh quote after the pre-write position
snapshot. Backend precision, minimum distances, funds, permissions and session
rules still apply. Validation cannot guarantee the eventual fill or stop price.

The approved `details` contains all SL/TP prices and expiry policies. These fields
are signed, journaled and submitted together in one `POST /addDeal` request using
`priceMode=1`, with neither `price` nor `priceTag`, as defined in the
[public FxServer Trader reference](https://mf-technologies.github.io/Developers-Platform/docs/fx-server/openapi-trader).
The adapter never substitutes a naked entry followed by a protection write.
Show every term, account binding, quote source and approval expiry before approval.

Protected submissions reread the contract quote and validate its current freshness
and SL/TP boundaries after authentication and after a single 401 token refresh,
before each dispatch. Quote retrieval is followed by another approval expiry,
trading policy and account/request binding check. An unavailable quote or failed
guard returns `REJECTED` with `LOCAL_GUARD_REJECTION`; this is
a local submission block, not a backend rejection or confirmation of a position.

For protected entry, a `dealRef` confirms a reference, not that protection is
present. The result remains `UNKNOWN` until `/positionDetail` matches the contract,
side and full requested amount, and protection read-back verifies the requested
SL/TP prices and expiry policies. When position detail exposes attached order
references, the adapter reads each working order through WebProxy `getOrderDetail`
and verifies its reference, contract, closing side, quantity and `liqList` link to
that exact position. It reads the price from `requestPrice` and the expiry policy
from `good`; WebProxy `goodTill` is a date, not a policy. It rechecks the position
and attachments after these reads. Missing, cancelled, unlinked or changed orders
cannot confirm protection, even if flat position fields match. Flat fields are
used only for responses that omit both attachment fields entirely.
Price and expiry policy are assessed independently after order linkage is verified.
A missing field cannot discard a confirmed mismatch in another field.

Inspect `details.protection_readback_source`, `protection_order_refs` and
`position_protection` for linked-order evidence and any inconsistent position
fields. Each completed read updates its source: `POSITION_DETAIL` for flat fields
or `LINKED_WORKING_ORDER_DETAIL` for attached orders. Flat-field reads remove
previous linked-order metadata. These reads do not repair backend discrepancies.
Inspect
`protection.requested`, `observed`, `status`, `checked_at_ms` and `reason`:

- `VERIFIED`: all requested terms matched at that read; the operation is `EXECUTED`.
- `UNKNOWN`: protection or entry evidence is incomplete; check the same intent.
- `MISMATCH`: reported protection differs; retain the reference and request manual
  review. Do not automatically repair, liquidate or submit a replacement.

Without a final reference, empty/malformed `200` and `202` responses require an
explicit original client-order-ID match plus matching position detail. Similar
contract/side/amount alone cannot confirm a protected entry. Read schemas do not
guarantee that ID; absent correlation, partial/netted quantities, propagation
delays, or an already-closed position may leave `UNKNOWN`. Keep the original
journal and ID after restart. Repeated execution calls return the saved result;
use `get_execution_status` for bounded read-back, never to submit another trade.
An unresolved mismatch stays manual-review pending a verifying read.

Completed results are cached observations, not a protection monitor or proof that
the position remains open. Protection expiry and later manual edits can change
current state; use current position tools to inspect it. Requested stops do not
guarantee a fill at the stop price. Market entry without SL/TP keeps its existing
reference/reconciliation behavior and returns no protection evidence.

## Pending-order creation

Use `submit_order` with `order_type=LIMIT` or `STOP` to open a new pending
order. Use `order_type=MARKET` for immediate entry and `edit_pending_order` to
change an existing working order. The adapter sets `close=false` in the
[FxServer request](https://mf-technologies.github.io/Developers-Platform/docs/fx-server/openapi-trader).

| Input | Meaning |
| --- | --- |
| `contract`, `amount`, `side` | Account contract code, contract units (not lots), and `BUY` or `SELL` |
| `order_type`, `price` | `LIMIT` or `STOP`, and a positive finite entry price |
| `good_till` | `0=Friday`, `1=Cancel` (default), `2=Day End`, using the backend's session calendar |
| `take_profit_price`, `stop_loss_price` | Optional positive finite protective prices relative to the entry price |
| `take_profit_good_till`, `stop_loss_good_till` | Optional protective-order policies using the same codes; require the corresponding price. Omitted policies explicitly inherit `good_till` |
| `ttl_seconds` | Local approval lifetime as an integer from 30 to 300 seconds (default 120). The tool rejects values outside this range. Use `good_till` for working-order expiration. |

Preparation requires a fresh account-specific quote. A BUY LIMIT is below the
current ask; BUY STOP is above the ask; SELL LIMIT is above the bid; SELL STOP
is below the bid. TP is above entry for BUY and below entry for SELL; SL is on
the opposite side. The adapter checks minimum amount, increments, and available
limits. The backend still enforces price precision, minimum distances, funds,
session rules, and permission. Preparation does not guarantee later acceptance.

The approval displays the account/environment, side, order type, entry price,
amount, all expiry policies and TP/SL, quote, and approval expiry. Approved
submission uses `POST /addOrder` with the saved fields and a stable `clientOrderId`.
HTTP 200 with a nonempty string `orderNo` supplies a receipt, not final success.
The adapter also reads back that reference and verifies the requested terms.
HTTP 202, an empty body, or a missing/invalid reference remains `UNKNOWN` until
read-back confirms the same request. A reference in HTTP 202 alone is insufficient.

Read-back validates the complete `getOrderToday` snapshot and looks across
working, executed, and cancelled orders for one explicit client-order-ID match,
or the original 200 receipt reference when the read model omits the ID,
with matching requested terms. Similar contract/side/amount alone never proves
ownership. Summary records use `buySell`; when full terms are unavailable there,
the adapter reads `getOrderDetail` with the reference and bucket-specific type
to verify order type, expiry, and TP/SL. Client order IDs are reserved across the
local journal, including after restart. A reference already confirmed for a
different pending-order intent cannot confirm another submission.
The public read schemas do not guarantee `clientOrderId`; if both correlation
sources are absent, changed terms prevent matching, or data is incomplete, retain `UNKNOWN`
and check the same intent or review account state. Never submit a replacement
while the original result is unresolved.

`EXECUTED` means the submission operation was confirmed, not that a position is
open. A reconciled result's `details.order_status` records the observed bucket
(`WORKING`, `EXECUTED`, or `CANCELLED`). This is one observation, not a live
lifecycle subscription. For `addOrder` references, use `get_working_orders` and
`get_order_detail` for the current order state. A market execution created by
`addDeal` is represented by a position, so use position tools for its current
state. Completed execution results remain cached. Edit/cancel require their own
preparation and approval.

## Setting or changing an existing position's SL/TP

1. Identify the open position with `get_open_positions` / `get_position_detail`.
2. Preview with `set_position_protection`, the exact `position_ref`, both positive
   absolute prices, and both expiry policies (`0=Friday`, `1=Cancel`, `2=Day End`).
   Each omitted policy defaults explicitly to `1=Cancel` in the adapter.
3. Review account binding, position reference, contract, side, full remaining
   amount, `prior_position`, all new terms, quote source, and approval expiry.
   Submit on the same tool using the returned `client_order_id`, then approve
   the saved terms in the human form.
4. Report `EXECUTED` only when the linked working orders verify the whole pair
   and its association with this submission. Otherwise check the same intent
   using `get_execution_status`; never submit a replacement for `UNKNOWN`.

This tool sets or changes **both** levels in one request. To preserve an existing
level, explicitly include its verified price and expiry policy alongside the
changed level. The approval card labels matching terms `UNCHANGED`. Null prior
terms mean `UNREPORTED`, not proof of absent protection; negative position-field
sentinels are not translated into removal instructions. Missing linked-order
terms block preparation rather than guessing their values.

Removal and single-sided omission are **not supported**: the
[published REST reference](https://mf-technologies.github.io/Developers-Platform/docs/fx-server/openapi-trader)
only defines positive prices, without a removal value or omitted-partner rule.
Do not substitute zero, null, -1, pending-order edit, or cancellation of a linked
order. This limitation needs a backend contract before the adapter can extend it.

The signature binds prior identity, quantity, prices, expiry policies and linked
references as well as the new request. Before each dispatch, including after
authentication/401 refresh, the adapter rechecks the original state and quote.
Closed, resized or reprotected positions block submission; another unresolved
local execution on the position must be reconciled first. These reads do not
provide an atomic backend compare-and-set: terminal/manual changes can still
race the final request.

A `200`, `202`, or returned order references alone cannot confirm the result.
Read-back verifies both orders' reference, contract, closing side, full quantity,
limit/stop type, `liqList` association, `requestPrice`, and `good` expiry policy.
Linked orders and position attachments are rechecked for concurrent changes.
WebProxy order-detail `limitOrStop` uses `false=limit` and `true=stop`; FxServer
position attachments use the opposite convention. Linked-order validation uses
the WebProxy convention, and its `good` field supplies the expiry policy.
Each member also requires its returned reference from a `200` response or a
matching original `clientOrderId`; absent correlation stays `UNKNOWN` even if
the current terms match. `protection` reports the term comparison separately
from `details.correlation_verified`. If read-back still matches the approved
prior state without correlation to this submission, the change remains
`UNKNOWN` and status checks continue with bounded read-only polling. The adapter
does not resubmit, including after restart. A different price or policy outside
that unchanged prior state, or a correlated update with wrong terms, requires
manual review. A closed/changed position after submission is not success.

The original signed intent, prior state and stable client ID survive restart.
Repeated execution returns its saved result, without another protection write.
Verified results are cached observations, not a continuing protection monitor
or a guarantee of future SL/TP fills. Actual demo/host acceptance is separate
from deterministic adapter tests.

## Approval and account binding

Each preparation returns `account_binding` (unverified environment, fingerprint, and
`LOCAL_CREDENTIAL_CONTEXT` basis) and `request_hash`. The fingerprint binds the
API key, username, trade key, and configured REST, WebSocket, and
ChartServer URLs without storing those credentials in the journal. A trailing
slash on a service URL does not change its binding.

The public token exchange and account-information schemas do not establish account
type or expose a stable authenticated account ID. This fingerprint identifies local configuration;
it does not verify backend account identity or API-key trade permissions. The
REST backend remains responsible for account authorization and Read/Trade scopes.

The request hash covers the exact REST method, path, and body, including the
client order ID where supported. A keyed approval signature additionally binds
the complete intent, confirmation token, expiry, quote summary, and account
binding. Changing a saved request and recalculating its public hash does not
restore approval. The signature is local integrity evidence; anyone with full
access to the local credentials can replace it. This is not remote user
authentication or cryptographic proof that a human clicked Approve.

Trading tools require trading enabled, explicit confirmation that the account
type is unverified, confirmation policy enabled, an unchanged binding and
acceptance in a human MCP form before submission. Compatibility `execute_*` calls
also require `approved=true` and the matching token and operation. The form is rendered from
the saved intent; a model argument alone is never approval. Decline, cancel,
timeout or a lost response revokes the unchanged, unsubmitted intent. The server
checks binding, terms and the original expiry again after the form response.
Unsupported clients cannot execute. An already submitted intent is blocked from
execution, including after restart: check its recorded result using
`get_execution_status`, even if the original preparation has expired.
Concurrent review calls do not create another form or submit another write.

Hosts must display the account configuration fingerprint, environment, operation,
contract/reference, amount, every requested change, price source, and expiry
before collecting approval. Preparation returns a copy of the stored intent.
The server validates the stored request; the host must not edit the summary or
claim approval of changed terms.

Binding checks also protect `get_execution_status` before backend reads, including
after restart. A missing binding/signature, changed credentials/configuration, or
changed saved intent returns `UNKNOWN` with `MANUAL_REVIEW`, without rewriting
the original journal or claiming that another account's position confirms the
trade. API-key rotation requires new preparation; unresolved intents remain for
manual reconciliation. Access-token refresh under the same API key does not
invalidate binding.

Legacy journals load without inventing an account binding or signing historical
approvals. Retain them and manually verify unresolved trades under their original
account. Use a separate journal path for another account. Do not delete an
unresolved journal or create replacement trades to work around this protection.

## Normalized execution states

The adapter must not turn a missing `dealRef`, `liqRef`, or `orderNo` into an automatic
retry. It returns one of:

- `EXECUTED`: a backend reference exists, or account state confirms the
  operation;
- `REJECTED`: the backend definitively rejected the request, or a local approval
  guard blocked submission (`LOCAL_GUARD_REJECTION`);
- `UNKNOWN`: the request may have reached the backend but cannot yet be
  uniquely reconciled.

For `UNKNOWN`, `get_execution_status` reconciles the same intent against account
state without submitting a mutation. It makes at most three read-back attempts,
with a ten-second timeout per attempt and one second between attempts. A write
without a reliable reference may also make one immediate read-back attempt.
Failed reads, including HTTP 404, 5xx, and timeouts, never turn a submitted write
into `REJECTED`. The model must not create a new intent or client order ID to
retry an unresolved operation.

Execution results expose:

| Field | Meaning |
| --- | --- |
| `last_checked_at_ms` | Local observation time for the latest response or read-back attempt, including failed reads; not broker execution time |
| `confirmation_evidence` | Backend reference, matched account position, confirmed position absence, matched pending order (`MATCHED_PENDING_ORDER`), matched order fields, cancelled-order record, API rejection, or `NONE` |
| `reconciliation_attempts` | Cumulative read-back attempts, retained across restarts; not mutation attempts |
| `last_check_error` | Safe read-back error summary; null when the latest check succeeded |
| `next_safe_action` | `NONE`, `CHECK_EXECUTION_STATUS`, `REVIEW_REJECTION`, or `MANUAL_REVIEW` |
| `retry_after_seconds` | Advisory delay before checking the same intent again; normally 30 seconds for `UNKNOWN` |

For a market order, HTTP `200` with `netting: true` and a liquidation
reference confirms a netting liquidation. The journal stores the reference as
`details.liquidation_reference`. If the order requested protection, the result
retains the liquidation receipt and returns `MANUAL_REVIEW` for the unverified
protection.

When the read budget is exhausted, the result stays `UNKNOWN` and the journal
is retained. There is no background polling or automatic resubmission. For
`CHECK_EXECUTION_STATUS`, wait the advisory delay, then check the same intent.
For `MANUAL_REVIEW`, inspect account state and resolve the access or journal
problem before another status check. A missing journal result is not proof that
the trade failed. Completed results are returned without further backend reads.

The confirmation token returned by a preparation tool binds execution to that
specific intent. The MCP host must obtain user approval before calling an
execution tool with `approved=true`; the boolean is a host workflow signal, not
an identity or authentication mechanism. The server then requests exact-intent
consent over MCP elicitation. A trusted chat/console host may relay only the
identical terms already approved by its user, once and before expiry. The server
cannot attest that an arbitrary client showed a real UI; native host acceptance
and controls against auto-response hooks remain separate requirements. See
[human confirmation](demo-trading.md#human-confirmation).

The adapter persists `UNKNOWN` before submitting a mutation, so cancellation
or a process restart does not lose the intent or client order ID. Status checks
do not reconcile while that intent's submission is still in progress, and
checks of the same intent are serialized.

For market orders, the pre-submission account snapshot excludes existing
positions from heuristic matching. Older journals without that snapshot need
an explicit client-order-ID match; a similar existing position is insufficient.
All market-order read-back validates raw order and position records before
matching trade fields and a unique reference. A position with an explicit
different client order ID is excluded even when its contract, amount, and side
match. Positions without an ID can only match when a pre-submission snapshot
exists; legacy journals never use that fallback, even when successive reads differ.
An order record's foreign client order ID also excludes its reference from
position fallback, even if the position omits that ID. Within this server's
execution journal, a reference already confirmed for another market intent
cannot be claimed again. Matching unresolved market intents block heuristic
confirmation without an explicit ID; separate ID-correlated executions can
still be confirmed. Ownership is rechecked after the detail read before
confirmation. Snapshot and saved baseline references use the same trimmed
representation.
Legacy records load without inventing a check timestamp or confirmation evidence.

Liquidation preparation saves `position_reduction`: the exact original reference,
contract, side, entry client ID, prior amount, requested close and expected remainder.
Amounts are contract units. Both the reduction and any nonzero remainder must
satisfy the account's minimum/increment rules; unavailable rules block preparation.
The same position and rules are checked again immediately before REST dispatch,
including after token refresh. Position changes require a fresh preparation and
human approval. There is no backend compare-and-set guarantee against an external
change after that final read.

Neither a receipt reference nor position disappearance alone confirms a close.
Both full and partial liquidation require matching liquidation detail plus the
exact remaining state in position detail and a valid account-wide snapshot.
Without a synchronous `liqRef`, bounded current-day liquidation reads also need
the closing leg's explicit `buyClientOrderId` or `sellClientOrderId` to match the
saved liquidation request, plus its contract, quantity and a timezone-bearing
execution time within the saved submission window. Original and closing legs are
identified by the saved position side and reference; `buyAsNewOrder` is not used
to infer their identity. Reported `origClientOrderId` / `liqClientOrderId` in the
history and the detail's original entry ID must not contradict the saved IDs.
A closing deal reference is not looked up as an executed pending-order reference.
IDs are scoped to a trade date; an older matching ID cannot confirm this close.
Without a receipt, that window ends at the original approval expiry. A later
asynchronous fill cannot be automatically attributed using a reused ID alone.
Missing ID/time/linkage or unavailable history remains `UNKNOWN`, even if
the observed quantity happens to match. Netting `dealRef` is not a liquidation
reference and is not substituted for one. Current-day history may not resolve an
older execution; retain the original journal and review authoritative history.

Results distinguish `observed_remaining_amount` from `confirmed_closed_amount`
and describe the correlation used. Recheck the original intent after `UNKNOWN`;
never approve a replacement to clear uncertainty. Legacy unresolved liquidations
without saved reduction terms require manual review and cannot be resubmitted.
Execution snapshot reads validate the raw position envelope, every record, and
its reference before using it as evidence. Malformed data blocks submission
before a write, or retains `UNKNOWN` during read-back; it is never an empty snapshot.

Edit/cancel preparation reads the original working order and binds its reference,
contract, side, amount, client ID, entry type/price, expiry, reported TP/SL and
association fields as `prior_order`. Review that state alongside the requested
changes. The adapter rereads it before dispatch, including after authentication
or token refresh; a fill, manual change or unresolved local mutation blocks the
new write. An edit also revalidates the resulting amount, entry and protection
against account rules and a fresh quote. These checks cannot make the separate
backend reads and write atomic; terminal changes can still race the request.

`cancelOrder` HTTP 200 confirms cancellation even with an empty response body.
The `EXECUTED` result includes the original `orderNo` as `reference` and the
received status in `details.submission_status_code`. After an ambiguous response,
the adapter checks the original `orderNo`. A matching cancelled record confirms
the order state (`CANCELLED_ORDER_RECORD`). Conflicting or missing records leave
the result `UNKNOWN`. A cancelled record does not report the actor.

An edit requires the original 200 receipt or a matching
mutation client ID, plus a working-order read-back of every changed and preserved
term. Matching requested fields alone cannot confirm an empty/202 response.
WebProxy read-back uses `good`, `takeProfitGood` and `stopLossGood` for integer
expiry policies; similarly named `*GoodTill` fields are dates.
WebProxy `limitOrStop` uses `false=limit` and `true=stop`; normalized
`prior_order.terms.limitOrStop` and FxServer requests use `true=limit` and
`false=stop`. Raw order-detail tool results retain the WebProxy convention.

Otherwise retain `UNKNOWN` and use `get_execution_status` for bounded read-only
reconciliation, including after restart or a duplicate-ID response. Do not retry
or replace the original operation. Legacy unresolved edit/cancel intents without
a signed `prior_order` require manual review; they are not silently upgraded.
Editing linked or closing protection orders through the pending edit tool is
unsupported. Use the dedicated position-protection workflow instead.

## Tool description rules

Every tool must state:

1. when it should be used;
2. when it should not be used;
3. whether it changes the account;
4. what tool normally follows it;
5. how an ambiguous backend result is handled.

Tool annotations are hints for MCP clients. Server-side configuration and
execution checks remain authoritative.
