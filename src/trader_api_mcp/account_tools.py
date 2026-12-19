"""Account and activity MCP tool registration."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Annotated

from mcp.server.fastmcp import FastMCP
from mcp.types import ToolAnnotations
from pydantic import Field

from .account_review import AccountReview, ActivityRequest, ActivityReview
from .backend import TraderBackend
from .models import AccountSnapshot, RiskSummary
from .risk_estimates import TradeRiskEstimate, TradeRiskRequest


def register_account_tools(
    server: FastMCP, backend: TraderBackend, ensure_started: Callable[[], Awaitable[None]],
    read_only: ToolAnnotations,
) -> None:
    @server.tool(annotations=read_only, structured_output=True)
    async def get_account_snapshot() -> AccountSnapshot:
        """Use when the user needs one current view of balance, open positions, and orders.

        This single response includes balance, open positions, and working,
        executed, and cancelled order groups; prefer it for a combined account
        raw-data question instead of separate current-state tools. For a bounded
        account review with per-source failures, use get_account_review. Do not
        use it for historical data or a live quote. This is read-only and does
        not change the account. Use get_contract_settings and get_latest_quote
        before preparing a trade. If the response is ambiguous, report the API
        error and do not infer an account state.
        """
        await ensure_started()
        return await backend.account_snapshot()

    @server.tool(annotations=read_only, structured_output=True)
    async def get_account_review(
        limit: Annotated[int, Field(ge=1, le=100, strict=True)] = 50,
    ) -> AccountReview:
        """Use for a bounded current account review, including after manual terminal changes.

        Fresh independent GETs return reported balance/margin metrics, positions and
        working/executed/cancelled order collections, at most limit records each.
        Check every source time, collection status and omission/invalid counts.
        COMPLETE empty arrays differ from PARTIAL/UNAVAILABLE, which are not empty
        account evidence. Reads are non-atomic; monetary currency remains UNKNOWN.
        No quote subscription, history, preparation or mutation. Events only suggest
        refreshing; this tool is not execution reconciliation or proof of a fill.
        Use get_risk_summary for grouped exposure, review_activity for dated history.
        """
        await ensure_started()
        return await backend.account_review(limit)

    @server.tool(annotations=read_only, structured_output=True)
    async def review_activity(request: ActivityRequest) -> ActivityReview:
        """Use for a bounded executed-order and liquidation activity review over explicit dates.

        Supply YYYY-MM-DD begin/end dates (1-31 inclusive days), currency settle/display,
        and limit 1-100 records per source. Dates use the backend's report semantics;
        timezone/boundary inclusion is unreported. No backend pagination is documented;
        never invent pages or claim full range coverage, including on empty results.
        Exact projected duplicates are removed. Inspect failures, truncation and source
        times. Report per-record PL/fees as supplied; do not sum cross-source commissions,
        per-lot storage, or invent total P&L, fees, net returns or currency conversions.
        No quote subscription or account changes. Use get_account_review for current
        positions/orders and get_execution_status for the original ambiguous intent.
        """
        await ensure_started()
        return await backend.activity_review(request)

    @server.tool(annotations=read_only, structured_output=True)
    async def get_open_positions() -> list[dict[str, object]]:
        """Use to inspect current open positions. Do not use it for order history
        or historical chart data. It is read-only; use prepare_liquidation for a
        known position. Do not infer that a position is closed from an event
        notification alone; refresh this tool after an ambiguous result.
        """
        await ensure_started()
        return await backend.positions()

    @server.tool(annotations=read_only, structured_output=True)
    async def get_risk_summary() -> RiskSummary:
        """Use for account risk, exposure, margin context or a grouped portfolio overview.

        Read-only: groups BUY/SELL, gross and signed net contract-unit amounts
        per contract, separately for open positions and working orders. Reports
        available equity, freeMargin and decimal marginRatio (2.2 = 220%).
        SL context distinguishes reported prices from unreported protection;
        absent summary fields do not prove there is no SL. Read position detail
        and linked orders to resolve unreported levels.
        UNKNOWN is not zero or proof of low risk; monetary currency basis and
        server freshness may be unknown. Never sum amounts across contracts,
        assume orders filled, or infer affordability, loss-at-stop or permission
        to trade. Reads are non-atomic; check each source's local read time.
        Use get_account_snapshot for raw account data, get_latest_quote for a
        price, and the separate prepare/approval/execute tools for any trade.
        This tool does not change approval policy or reconcile an execution.
        """
        await ensure_started()
        return await backend.risk_summary()

    @server.tool(annotations=read_only, structured_output=True)
    async def estimate_trade_risk(request: TradeRiskRequest) -> TradeRiskEstimate:
        """Use for a proposed Forex trade's loss-at-stop or absolute risk-budget size.

        Supply an exact API contract, BUY/SELL, absolute stop_loss and amount,
        or risk_budget with its explicit currency (or both). Uses a fresh quote
        as hypothetical entry: ask for BUY, bid for SELL. Only category=0 linear
        Forex in its reported counter currency is supported; other products and
        currency conversions are unavailable. Never substitute model arithmetic.
        Sizing needs positive reported lot/account caps and complete quantities;
        missing caps are not unlimited. Check each calculation's status, inputs,
        source times and limitations. This is not existing-position P/L, maximum
        guaranteed loss, margin affordability or trading permission. It creates
        no intent, approval or order. Use get_risk_summary for account exposure;
        any subsequent trade still needs its own prepare/approval/execute flow.
        """
        await ensure_started()
        return await backend.estimate_trade_risk(request)

    @server.tool(annotations=read_only, structured_output=True)
    async def get_working_orders() -> dict[str, list[dict[str, object]]]:
        """Use to inspect working, executed, and cancelled orders. Do not use it
        to submit, edit, or cancel an order. It is read-only; use it after an
        ambiguous order response before any further action, and never infer that
        a missing record proves a mutation failed.
        """
        await ensure_started()
        return await backend.orders()

    @server.tool(annotations=read_only, structured_output=True)
    async def get_order_history(
        begin_date: str, end_date: str, currency: str = ""
    ) -> list[dict[str, object]]:
        """Use for executed-order history over a date range.

        Do not use it for current working orders or current positions; use
        get_working_orders or get_open_positions for those. This is read-only
        and does not change the account. Use order references from addOrder with
        get_order_detail, and market references from addDeal with
        get_position_detail when more detail is needed.
        An unavailable or malformed history response is an error, not an empty
        trading history. This raw compatibility read has no coverage metadata;
        prefer review_activity for bounded summaries and source limitations.
        """
        await ensure_started()
        return await backend.order_history(begin_date, end_date, currency)

    @server.tool(annotations=read_only, structured_output=True)
    async def get_deal_history(
        begin_date: str, end_date: str, currency: str = ""
    ) -> list[dict[str, object]]:
        """Use for completed liquidation/deal history over a date range.

        Do not use it to inspect current open positions or to submit a close.
        This is read-only; use get_open_positions for current state and
        prepare_liquidation for a known open position. A missing or ambiguous
        response must not be treated as proof that no deals exist. This raw
        compatibility read has no coverage metadata; prefer review_activity for
        bounded summaries and source limitations.
        """
        await ensure_started()
        return await backend.deal_history(begin_date, end_date, currency)

    @server.tool(annotations=read_only, structured_output=True)
    async def get_position_detail(order_ref: str) -> dict[str, object] | None:
        """Use when a known position reference needs its detailed state.

        Do not use it as a general position list or as execution confirmation
        after a timeout without checking the account state again. This is
        read-only; normally use get_open_positions first to obtain a reference.
        Market executions created by addDeal are positions, so use this tool
        for their reference instead of get_order_detail.
        A null result means the reference was not found at that read time.
        """
        await ensure_started()
        return await backend.position_detail(order_ref)

    @server.tool(annotations=read_only, structured_output=True)
    async def get_order_detail(order_ref: str, order_type: int) -> dict[str, object] | None:
        """Use for one order's detail by reference.

        Pass order_type 1 for working, 2 for executed, or 3 for cancelled.
        Do not use it to edit or cancel an order. This is read-only; use the
        matching preparation tool for a mutation. A null result is only a
        point-in-time lookup result and must not prove a previous mutation failed.
        Use this tool for order references created by addOrder. For a market
        execution created by addDeal, use get_open_positions or get_position_detail.
        If the API returns 404, do not retry blindly: verify the reference source
        and use the position tools for addDeal executions.
        """
        await ensure_started()
        return await backend.order_detail(order_ref, order_type)
