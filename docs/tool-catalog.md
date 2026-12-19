# MCP Tool Catalog

Find the tool for a task. The server exposes the registered descriptions and
schemas through `tools/list`.

| Task | Reference |
| --- | --- |
| Review balances, positions, orders or activity | [Account and market data](#account-and-market-data) |
| Get prices, bars, market status or indicators | [Market data tools](#account-and-market-data) and [freshness](#freshness-and-market-status) |
| Prepare, approve or reconcile an order | [Trading workflow](#trading-workflow) and [execution states](#normalized-execution-states) |
| Reuse a review or preparation workflow | [Prompts and resources](#workflow-prompts-and-resource) |
| Maintain an existing integration | [Compatibility](#compatibility) |

## Account and market data

| Tool | Use when | Side effect | Public API capability |
| --- | --- | --- | --- |
| `get_account_snapshot` | The user needs one current view of balance, positions, and orders | Read-only | Account, position, and order reference in the Developer Platform |
| `get_account_review` | The user asks for a bounded current account review, including manual changes | Read-only | Fresh account balance and raw position/order reads, per-source timing and partial/empty distinctions |
| `review_activity` | The user asks about executed orders and liquidations over explicit report dates | Read-only | WebProxy date/currency queries; capped records, unknown range coverage and unavailable aggregate totals |
| `get_risk_summary` | The user asks about portfolio amounts, exposure, or margin context | Read-only | FxServer account balance and complete WebProxy position/order snapshots |
| `estimate_trade_risk` | The user requests a proposed Forex loss-at-stop or an absolute risk-budget amount | Read-only | Exact contract settings, fresh Price Agent quote and account quantities; counter-currency scenarios only |
| `get_open_positions` | The user asks what positions are open | Read-only | Position reference in the Developer Platform |
| `get_working_orders` | The user asks about orders or an ambiguous execution | Read-only | Order reference in the Developer Platform |
| `get_order_history` | The user asks for executed orders over a date range | Read-only | WebProxy executed-order history |
| `get_deal_history` | The user asks for completed liquidation/deal history over a date range | Read-only | WebProxy liquidation history |
| `get_position_detail` | A known position reference needs detailed state | Read-only | FxServer position detail; use for market executions created by `addDeal` |
| `get_order_detail` | A known `addOrder` reference needs working, executed, or cancelled detail | Read-only | WebProxy order detail |
| `get_contract_settings` | Before trading, to validate availability and amount rules | Read-only | Contract settings reference in the Developer Platform |
| `get_trading_hours` | The user asks for a contract's weekly trading schedule | Read-only | WebProxy contract trading-hour reference in the Developer Platform |
| `get_market_status` | The user asks whether the market is open or quote/candle data is fresh | Read-only | Combines weekly hours, per-contract Price Agent timing, and completed Chart Server bars |
| `get_latest_quote` | The user needs the current account-specific bid/ask | Read-only | Price Agent through the Python Client |
| `get_historical_bars` | The user needs completed candles for chart or strategy analysis | Read-only | Chart code and Realtime Chart Server reference in the Developer Platform |
| `open_candle_chart` | The user wants to see candles and switch contract/period in a browser | Starts a read-only loopback viewer on explicit request | The same validated completed ChartServer history; no terminal control or financial mutation |
| `analyze_indicators` | The user requests RSI, SMA, EMA or moving-average crossovers | Read-only | Completed ChartServer history; deterministic local calculation |

### Error recovery and tool routing

Tool errors are actionable MCP tool errors. The message identifies a safe
category, preserves the upstream HTTP status when available, and may name the
next action or a better tool. A 404 does not mean that another tool should be
called automatically: the reference or contract must match the alternative
tool's resource.

| Situation | Correct next step |
| --- | --- |
| `addOrder` reference needs working/executed/cancelled order detail | Use `get_order_detail` with the matching `order_type` (1/2/3). |
| `addDeal` market execution needs current position state | Use `get_open_positions`, then `get_position_detail`. |
| Chart open price is unavailable | Use `get_latest_chart_bar` for a chart value or `get_latest_quote` for bid/ask, only when that matches the question. |
| Authentication or permission error | Check the saved API key/account permissions and run the local health/doctor check. Do not expose or paste credentials. |
| Timeout, transport failure or 5xx | Check service health and current account state before retrying. Never resubmit an ambiguous trade. |

Categories are `authentication`, `authorization`, `validation`, `not_found`,
`market_data`, `response`, `transport`, `upstream`, and `unknown`. Business-rule
errors retain the owning tool's message; `unknown` means the source has not
provided a more specific category yet. They are not converted into a generic
404.

For chart delivery, see [candle charts](candle-charts.md). The returned link is
local to the MCP computer, not an embedded chart or a remotely reachable service.
The viewer supports manual snapshots, not streaming quotes; calendar-month
completion remains unverified and is not offered. Ordinary data tools do not
start the viewer.

`get_trading_hours` returns `weekday` using the WebProxy convention `1=Sunday,
2=Monday, through 7=Saturday`; the API does not provide a timezone.

Prefer the [bounded account/activity reviews](account-review.md) for summaries.
The existing raw tools remain compatible but do not expose collection coverage
metadata. History has no published pagination; do not infer complete-range P&L
or fees from a returned array, or start a quote subscription for account review.

The model should use `get_latest_quote` for current bid/ask and
`get_historical_bars` for completed candles. Use `get_trading_hours` when the
user asks about the configured weekly schedule, but do not present its result
as proof that the market is open now: the response does not include timezone,
holidays, exceptional sessions, or current market status. Historical bars are
not a replacement for the live quote stream.

For calculated indicators, use `analyze_indicators` rather than model arithmetic.
Its [calculation contract](indicator-analysis.md) defines parameters, numerical
conventions, warm-up, bounded history pages and quality gates. It does not need
a quote subscription and does not prepare or execute trades. The existing
`review_strategy_inputs` prompt remains a raw data-quality review.

### Portfolio and margin context

For a proposed trade's calculated price loss or risk-budget amount, use
`estimate_trade_risk` and its [calculation boundaries](risk-estimates.md).
Unavailable currency conversions or account constraints must not be replaced
with model arithmetic. It does not calculate backend settlement P/L or permit
a trade. SL context in `get_risk_summary` distinguishes reported levels from
unreported fields; neither a missing field nor a positive price alone proves
whether a broker stop is active.

`get_risk_summary` reads `accountBalance`, `getPositionToday`, and
`getOrderToday` without subscribing to quotes or writing an execution journal.
It returns per-source local start/completion times. These are separate reads,
not an atomic snapshot or evidence of backend freshness.

`open_positions` and `working_orders` each report a record count and
`by_contract` BUY, SELL, gross (`BUY + SELL`) and signed net (`BUY - SELL`)
amounts in contract units, not lots. Contracts are never summed together.
Working-order quantities remain separate from filled positions; they are not
guaranteed additional exposure, particularly for closing/conditional orders.
Net zero does not remove gross exposure in hedged positions.

Only successfully read, complete collections have status `COMPLETE`. An empty
complete collection means zero records. A missing collection, invalid record,
duplicate reference or failed read makes the whole section `UNKNOWN`, with a
null count and no totals; do not interpret that as an empty portfolio. The
adapter validates the raw collections so malformed records cannot be silently
dropped by the client. Other successfully read sections remain available.

`account_metrics` preserves valid finite API numeric values, including zero
and negative free margin. Missing/invalid fields have status `UNKNOWN` and a
null value. Ratios retain decimal units (`2.2` means `220%`). Monetary fields
use `API_MONETARY_VALUE` and currency `UNKNOWN`: the published response does
not establish which currency applies to each amount. `settleCurrency` and
`displayCurrency` are returned as context, without guessing a conversion.

This is a descriptive summary, not a risk score or permission to trade. It
does not calculate used margin, portfolio notional, currency concentration,
loss-at-stop, or pre-trade affordability. Use the separate approval workflow
for trading and `get_execution_status` for reconciliation. Account binding
identifies the local configuration, not a verified backend account ID.

### Freshness and market status

`get_latest_quote` includes `freshness`. The adapter records each contract's
stream update using a monotonic clock for age and local UTC receive time for
`timestamp_ms`. This is not a broker timestamp or a guarantee of upstream quote
latency. Another symbol's updates cannot refresh this contract's age. The default
age limit is 30 seconds (`TRADER_MCP_QUOTE_MAX_AGE_SECONDS`). Market-order
preparation rejects quotes whose freshness is not `FRESH`.

`get_historical_bars` returns an object containing `bars`, `requested_count`,
`freshness`, and `irregular_intervals`, rather than a bare array. Candle timestamps
are bar start times; freshness uses the latest completed bar's end time. The age
limit is one period plus 30 seconds of publication grace
(`TRADER_MCP_BAR_GRACE_SECONDS`). For M1, a bar ending at 10:01 stays recent until
10:02:30. This is an adapter policy, not a backend publication guarantee. Empty
data is `UNAVAILABLE`; invalid timing/prices and calendar-month completion are
`UNKNOWN`. Interval breaks are reported separately: they may be session breaks,
not missing feed records. A fresh tail does not prove the whole series is complete.

`get_market_status` returns quote and bar freshness with the weekly schedule.
Each source retains its own check time; the reads are not atomic. API/transport
failures are reported separately as unavailable sources, without guessing a
market state. The current API cannot establish open/closed status, so
`market_state` remains `UNKNOWN`. Fresh quotes, old bars, and an empty schedule
do not establish whether an order will be accepted. Contract rules and the
trading API still decide acceptance.

## Public REST endpoint coverage

These mappings refer to the Trader operations in the Developer Platform's
downloadable OpenAPI specifications. Tools may combine operations or return a
projection of the upstream response.

| Service | REST operation | MCP tool or owner |
| --- | --- | --- |
| FxServer | `POST /addDeal`, `POST /addOrder` | `submit_order` |
| FxServer | `POST /editOrder` | `edit_pending_order` |
| FxServer | `POST /cancelOrder` | `cancel_pending_order` |
| FxServer | `POST /liquidate` | `close_position` |
| FxServer | `POST /editDealOcoPair` | `set_position_protection` |
| FxServer | `GET /accountBalance` | `get_account_balance` |
| FxServer | `GET /positionDetail` | `get_position_detail` |
| FxServer | `GET /chartCode` | `get_chart_codes` |
| FxServer | `GET /updateEventStream` | `wait_for_position_update` waits for a named `PositionUpdate` event and returns its affected references. Use a fresh account or position read to confirm state. |
| WebProxy | `GET /api/accountInformation` | `get_account_currencies` returns display and settle currency settings. |
| WebProxy | `GET /api/contractSetting` | `get_contract_settings` |
| WebProxy | `GET /api/getContractSetting` | `get_contract_setting` |
| WebProxy | `GET /api/contractSetting/{contractCode}/tradingHour` | `get_trading_hours` |
| WebProxy | `GET /api/getPositionToday`, `GET /api/getOrderToday` | `get_open_positions`, `get_working_orders` |
| WebProxy | `GET /api/getOrderDetail` | `get_order_detail` |
| WebProxy | `GET /api/executedOrder`, `GET /api/liquidation` | `get_order_history`, `get_deal_history` |
| WebProxy | `GET /api/openPosition`, `GET /api/cashMovement` | `get_report_open_positions`, `get_cash_movements` |
| WebProxy | `GET /api/lastConsecutiveTrade`, `GET /api/statementSummary` | `get_last_trade_streak`, `get_statement_summary` |
| WebProxy | `GET /api/getLiquidationToday`, `GET /api/getLiquidationDetail` | `get_today_liquidations`, `get_liquidation_detail` |
| WebProxy | `POST /api/tokens/auth`, `GET /api/tokens/traderConfig` | Client authentication and setup. Responses contain an access token or a trade key. |
| Chart Server | `GET /api/instrumentnames` | `get_chart_instruments` |
| Chart Server | `GET /api/instrument/{instrument}/live-statistics` | `get_chart_live_statistics` |
| Chart Server | `GET /api/instrument/{instrument}/open-price` | `get_chart_open_price` |
| Chart Server | `GET /api/instrument/{instrument}/getLastBar/{periodType}` | `get_latest_chart_bar` |
| Chart Server | `GET /api/instrument/{instrument}/getChartBarsByEndTimeAndBarNumber/{periodType}/{barNumber}` | `get_historical_bars` returns completed bars. |

## Trading workflow

| Task | Tool |
| --- | --- |
| Place a new market, limit or stop order | `submit_order` |
| Edit a working order | `edit_pending_order` |
| Cancel a working order | `cancel_pending_order` |
| Close all or part of a position | `close_position` |
| Set both stop-loss and take-profit levels | `set_position_protection` |
| Check an unclear result | `get_execution_status` |

Start with [Demo Trading](demo-trading.md#market-order-workflow) for a worked
preview, human approval and result check. See the [execution reference](execution-reference.md)
for protection, read-back and account binding.

## Normalized execution states

- `EXECUTED` confirms the operation. For pending orders, it confirms submission.
  Use `get_order_detail` to check fills for `addOrder` references. Market
  executions created by `addDeal` are positions; use `get_open_positions` or
  `get_position_detail` for their current state.
- `REJECTED` means the API rejected the request or a local check blocked submission.
- `UNKNOWN` means the result is unresolved. Check the original request with
  `get_execution_status` and keep the account configuration and journal.

See the [execution result reference](execution-reference.md#normalized-execution-states)
for evidence fields and read-back behavior.

## Workflow prompts and resource

These are standard MCP prompts and resources, separate from `tools/list`.
Prompts are selected by the user; resources are context supplied by the host.
They do not grant permission, prove human approval, or bypass tool guards.

| Prompt | Arguments | Resulting workflow |
| --- | --- | --- |
| `review_account` | None | Calls `get_account_review` once for bounded current records, metrics and per-source limitations; no preparation or execution |
| `prepare_trade_plan` | `contract`, `side`, `amount`; optional SL/TP prices and good-till policies, all strings | Checks contract rules, market data, and portfolio context, then previews a market order with `submit_order` |
| `reconcile_execution` | Exactly one of `client_order_id` (digits as a string) or the legacy `intent_id` | Calls `get_execution_status` once for the original request and explains the evidence and next safe action |
| `review_strategy_inputs` | `contract`, optional `period_type` (default `"1"`) and `count` (default `"200"`), all strings | Reads completed bars then the same contract's quote; reports data quality without indicators or trading |

For `prepare_trade_plan`, use an exact API contract code, `BUY` or `SELL`, and a
positive finite amount in contract units, not lots. The server validates these
arguments before rendering the prompt. For example:

```json
{"contract": "USDJPY", "side": "BUY", "amount": "100000"}
```

This symbol and amount are examples. Use `get_contract_settings` to confirm
the API contract code and permitted amount for your account; a terminal display
name may differ from that code.

For recovery, pass the original `client_order_id` for order submission with
`submit_order`, `edit_pending_order`, `close_position` or `set_position_protection`. Cancellation and legacy two-tool workflows use the
case-sensitive `intent_id`.
`PREPARED` means not yet submitted; `UNKNOWN`
and a null status are not evidence of failure. A null status means no execution
result is recorded, even if an intent exists from preparation alone. Preserve
the journal and account configuration after restart. Follow the returned `next_safe_action`;
retry timing is advice for a later status check, not an automatic polling or
resubmission loop. `EXECUTED` confirms that operation, not the current position
state or a pending-order fill.

Strategy-input review accepts supported ChartServer period codes and 1-1000
completed candles. It reports each source's timing separately, incomplete
lookback, and interval breaks. A fresh latest candle does not prove series
continuity; breaks may be session closures. Stale/unknown bars cannot support
a current signal, and a stale quote cannot support current execution. This
workflow does not calculate indicators or claim that a strategy is ready.

The plan stops when contract validation fails, quote freshness is not `FRESH`,
or portfolio collections are `UNKNOWN`. Unknown schedule/timezone information
does not establish a closed market; historical bars are not required for this
market-order plan. Preparation still validates its own current quote and
request. No prompt calls an `execute_*` tool or substitutes a different trade.

`execution_policy` is an `application/json` resource at
`trader://policy/execution`. It exposes the local configuration fingerprint,
unverified account type, effective execution policy, approval requirements, freshness
limits, and unresolved-execution recovery rules. It contains no API credentials,
service URLs, account records, confirmation tokens, or journal contents.
Backend permissions and account identity are not verified by this resource.

Read the resource before each workflow. Each rendered prompt embeds a fresh
copy, so an API-driven host can use `prompts/get` without a separate policy
read. Retrieving a prompt or this resource does not log in, fetch market data,
or create an approval intent; tools perform those steps when the host runs the
workflow. There is no background resource subscription or quote stream here.

The host decides how to present prompt selection and resources. If its UI does
not expose them, ordinary natural-language tool requests still work. After a
plan, use the existing exact-intent approval and execution workflow; selecting
the prompt is not approval.

Protocol references: [MCP prompts](https://modelcontextprotocol.io/specification/2025-11-25/server/prompts)
and [MCP resources](https://modelcontextprotocol.io/specification/2025-11-25/server/resources).

## Compatibility

<details>
<summary>Earlier trading tool names</summary>

| Earlier tool or tool pair | Recommended tool |
| --- | --- |
| `submit_market_order`, `prepare_market_order` / `execute_market_order` | `submit_order` with `MARKET` |
| `submit_pending_order`, `prepare_pending_order` / `execute_pending_order` | `submit_order` with `LIMIT` or `STOP` |
| `prepare_edit_order` / `execute_edit_order` | `edit_pending_order` |
| `prepare_cancel_order` / `execute_cancel_order` | `cancel_pending_order` |
| `prepare_liquidation` / `execute_liquidation` | `close_position` |
| `prepare_position_protection` / `execute_position_protection` | `set_position_protection` |

The two-tool flows use the original `intent_id` and confirmation token for the
execution step. Pass that same `intent_id` to `get_execution_status` when the result
is unclear.

</details>

### Earlier section links

| Section | Current location |
| --- | --- |
| <a name="market-order-by-client-order-id"></a>Market order by client order ID | [Market order workflow](demo-trading.md#market-order-workflow) |
| <a name="pending-order-by-client-order-id"></a>Pending order by client order ID | [Pending orders](demo-trading.md#pending-orders) |
| <a name="edit-a-pending-order"></a>Edit a pending order | [Trading tools](#trading-workflow) |
| <a name="cancel-or-manage-positions"></a>Cancel or manage positions | [Trading tools](#trading-workflow) |
| <a name="existing-trading-tools"></a>Existing trading tools | [Compatibility](#compatibility) |
| <a name="market-entry-with-optional-protection"></a>Market entry with optional protection | [Execution reference](execution-reference.md#market-entry-with-optional-protection) |
| <a name="pending-order-creation"></a>Pending-order creation | [Execution reference](execution-reference.md#pending-order-creation) |
| <a name="setting-or-changing-an-existing-positions-sltp"></a>Setting or changing an existing position's SL/TP | [Execution reference](execution-reference.md#setting-or-changing-an-existing-positions-sltp) |
| <a name="approval-and-account-binding"></a>Approval and account binding | [Execution reference](execution-reference.md#approval-and-account-binding) |
| <a name="tool-description-rules"></a>Tool description rules | [Execution reference](execution-reference.md#tool-description-rules) |

<a name="machine-readable-reference"></a>
For complete input and output schemas, see [Export the tool catalog](maintainer-guide.md#machine-readable-reference).
