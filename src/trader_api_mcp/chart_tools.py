"""Chart viewer MCP tool registration."""

from __future__ import annotations

from collections.abc import Awaitable, Callable

from mcp.server.fastmcp import FastMCP
from mcp.types import ToolAnnotations

from .chart_viewer import ChartViewer
from .charts import ChartRequest, ChartView


def register_chart_tools(
    server: FastMCP, chart_viewer: ChartViewer, ensure_started: Callable[[], Awaitable[None]],
    read_only: ToolAnnotations,
) -> None:
    @server.tool(annotations=read_only, structured_output=True)
    async def open_candle_chart(request: ChartRequest) -> ChartView:
        """Use when the user wants to SEE a candle chart, not just OHLC data.

        Creates a loopback browser-viewer link using validated completed ChartServer
        history. Open or show the returned URL on the SAME computer as this MCP
        process; a remote host's localhost URL is not trader-visible delivery.
        This does not launch a browser or embed a native host chart automatically.
        The viewer supports exact API contract codes, period selection and explicit
        refresh. It is a historical snapshot, not a live price stream or control of
        the mF terminal. STALE history is labelled; invalid/unavailable history is
        not plotted. No trades, drawings or indicators are changed. Use
        get_historical_bars for raw data, analyze_indicators for calculations and
        get_latest_quote for an account-specific bid/ask. The link lasts only while
        this MCP process runs; restarting it invalidates the old viewer link.
        """
        await ensure_started()
        return await chart_viewer.open(request)
