"""Market data MCP tool registration."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Annotated

from mcp.server.fastmcp import FastMCP
from mcp.types import ToolAnnotations
from pydantic import Field

from .backend import TraderBackend
from .indicators import AnalysisBatch, AnalysisRequest
from .models import HistoricalBars, MarketStatus, Quote


def register_market_tools(
    server: FastMCP, backend: TraderBackend, ensure_started: Callable[[], Awaitable[None]],
    read_only: ToolAnnotations,
) -> None:
    @server.tool(annotations=read_only, structured_output=True)
    async def get_contract_settings() -> list[dict[str, object]]:
        """Use before trading to validate contract availability, lot rules,
        amount limits, and tradability for the current account. Do not use it as
        a price source or to submit a trade. It is read-only; normally follow it
        with get_latest_quote or a preparation tool. Treat an unavailable
        response as a validation failure.
        """
        await ensure_started()
        return await backend.contract_settings()

    @server.tool(annotations=read_only, structured_output=True)
    async def get_trading_hours(contract: str) -> list[dict[str, object]]:
        """Use before preparing a trade when the user needs a contract's weekly
        trading schedule. This is read-only and returns the WebProxy schedule;
        weekday uses 1=Sunday, 2=Monday, through 7=Saturday.
        it does not prove that the market is open now because timezone, holidays,
        and exceptional sessions may be outside this response. Still use the
        trading API response as authoritative, and use get_latest_quote for the
        current account-specific price.
        """
        await ensure_started()
        return await backend.trading_hours(contract)

    @server.tool(annotations=read_only, structured_output=True)
    async def get_latest_quote(contract: str) -> Quote:
        """Use when the user needs the current account-specific bid and ask for a
        contract. Do not use it for completed candles or as proof that a trade
        executed. This uses the live Price Agent stream and is read-only; normally
        follow it with a preparation tool only when freshness.status is FRESH.
        STALE or UNKNOWN prices must not inform a new trade. The timestamp is
        local per-contract receive time, not the broker's quote creation time.
        A recent quote does not prove that the market is open.
        """
        await ensure_started()
        return await backend.latest_quote(contract)

    @server.tool(annotations=read_only, structured_output=True)
    async def get_historical_bars(
        contract: str, period_type: int = 1, count: int = 200
    ) -> HistoricalBars:
        """Use for chart or strategy analysis requiring completed historical bars.
        Do not use this as a replacement for the live quote tool or as execution
        confirmation. This is read-only; normally follow it with a separate
        quote or preparation request. Returns bars plus freshness and
        irregular_intervals. Do not calculate a current signal when freshness
        is STALE, UNKNOWN, or UNAVAILABLE. Check interval breaks before analysis;
        session closures can cause breaks, so do not assume they prove feed loss.
        """
        if count < 1 or count > 1000:
            raise ValueError("count must be between 1 and 1000.")
        await ensure_started()
        return await backend.historical_bars(contract, period_type, count)

    @server.tool(annotations=read_only, structured_output=True)
    async def analyze_indicators(
        requests: Annotated[list[AnalysisRequest], Field(min_length=1, max_length=4)],
    ) -> AnalysisBatch:
        """Calculate RSI/SMA/EMA and RSI thresholds or moving-average crossovers from
        completed ChartServer candles. Use this for technical analysis instead of model
        arithmetic or get_latest_quote; get_historical_bars is for raw OHLC.
        Supply exact API contract codes and period codes (1=M1, 2=H1, 6=M5, 7=M15).
        Each series permits count+offset <=1000, up to 6 indicators and 50 output points;
        offset skips newest completed bars and is a moving-window page, not a stable cursor.
        Check per-series issues, missing warm-up, input range and freshness. LIMITED data
        supports historical values only; null conditions are not a neutral signal. Current
        conditions never authorize trading or establish that the market is open.
        Individual history failures are returned per series. No orders or quote stream.
        """
        await ensure_started()
        return await backend.analyze_indicators(requests)

    @server.tool(annotations=read_only, structured_output=True)
    async def get_market_status(contract: str, period_type: int = 1) -> MarketStatus:
        """Use when the user asks whether a market is open or its data is fresh.

        Read-only: checks quote, completed bars, and weekly trading hours.
        market_state stays UNKNOWN because the API schedule has no timezone
        or holiday calendar. Never equate fresh data with an open market or
        stale/unavailable data with a closed one. Report each source's status
        and timestamp separately; this is not an atomic snapshot. If the user
        wants a trade, use get_contract_settings and the approval workflow next.
        This tool does not place trades or prove execution; use
        get_execution_status for execution reconciliation.
        """
        await ensure_started()
        return await backend.market_status(contract, period_type)
