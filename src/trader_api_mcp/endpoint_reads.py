"""Read-only operations backed by the public Trader API."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from contextlib import aclosing
from datetime import date
from typing import Annotated, Any, Literal
from urllib.parse import quote

import httpx
from httpx_sse import SSEError, aconnect_sse
from mcp.server.fastmcp import FastMCP
from mcp.types import ToolAnnotations
from pydantic import Field

from .backend import TraderBackend, _market_contract
from .position_events import PositionUpdateNotification, parse_position_update
from .trader_client import ApiError

Currency = Literal["settle", "display"]
ReportDate = Annotated[date, Field(description="Report date in YYYY-MM-DD format.")]
ChartPeriod = Annotated[int, Field(strict=True, ge=1, le=20)]


class EndpointReads:
    def __init__(self, backend: TraderBackend) -> None:
        self.backend = backend

    async def webproxy(self, path: str, **params: str) -> Any:
        response = await self.backend._authenticated_request(
            "GET", self.backend._webproxy_base(), path, params=params,
        )
        return self.backend._response_json(response, path)

    async def public(self, base: str, path: str) -> Any:
        client = self.backend._require_client()
        response = await client._request("GET", f"{base.rstrip('/')}/{path}")
        return self.backend._response_json(response, path)

    async def chart_codes(self) -> dict[str, str]:
        payload = await self.public(self.backend.settings.fxserver_rest_url, "chartCode")
        return _mapping(payload, "chartCode")

    async def chart_instrument(self, contract: str, operation: str) -> dict[str, object]:
        code = _market_contract(contract)
        codes = await self.chart_codes()
        if code not in codes:
            raise ApiError(
                "No chart instrument mapping exists for this contract.",
                category="market_data",
            )
        instrument = quote(codes[code], safe="")
        payload = await self.public(
            self.backend.settings.chart_server_url, f"api/instrument/{instrument}/{operation}",
        )
        return _object(payload, operation)

    async def next_position_update(self, wait_seconds: int) -> PositionUpdateNotification | None:
        client = self.backend._require_client()
        url = f"{self.backend._fxserver_base().rstrip('/')}/updateEventStream"
        try:
            async with asyncio.timeout(wait_seconds):
                headers = await client._auth_headers()
                for attempt in range(2):
                    if attempt:
                        token = await client.access_token(force=True)
                        headers["Authorization"] = f"Bearer {token}"
                    async with aconnect_sse(
                        client._http, "GET", url, headers=headers, timeout=None,
                    ) as source:
                        if source.response.status_code == 401 and attempt == 0:
                            continue
                        source.response.raise_for_status()
                        async with aclosing(source.aiter_sse()) as events:
                            async for event in events:
                                event_name = event.event
                                if event_name.lower() not in {"positionupdate", "position_update"}:
                                    continue
                                notification = parse_position_update(
                                    event_id=event.id or None, event_name=event_name,
                                    data_lines=[event.data],
                                )
                                if notification is not None and notification.affected_refs:
                                    return notification
                        raise ApiError("The account update stream ended before the read completed.")
        except TimeoutError:
            return None
        except httpx.HTTPStatusError as error:
            raise ApiError(
                "The account update stream rejected the request.",
                status_code=error.response.status_code,
            ) from None
        except (httpx.RequestError, SSEError):
            raise ApiError("The account update stream could not be read.") from None
        raise ApiError("The account update stream could not be opened.")


def _object(payload: Any, operation: str) -> dict[str, object]:
    if not isinstance(payload, dict):
        raise ApiError(f"{operation} response had an unexpected shape.", category="response")
    return payload


def _records(payload: Any, operation: str) -> list[dict[str, object]]:
    if not isinstance(payload, list) or not all(isinstance(row, dict) for row in payload):
        raise ApiError(f"{operation} response had an unexpected shape.", category="response")
    return payload


def _mapping(payload: Any, operation: str) -> dict[str, str]:
    if not isinstance(payload, dict) or not all(
        isinstance(key, str) and isinstance(value, str) and value.strip()
        for key, value in payload.items()
    ):
        raise ApiError(f"{operation} response had an unexpected shape.", category="response")
    return payload


def _report_params(begin_date: date, end_date: date, currency: Currency) -> dict[str, str]:
    if not 0 <= (end_date - begin_date).days < 31:
        raise ValueError("Request 1 to 31 inclusive report days in chronological order.")
    return {
        "beginDate": begin_date.isoformat(), "endDate": end_date.isoformat(), "currency": currency,
    }


def register_endpoint_reads(
    server: FastMCP, backend: TraderBackend, ensure_started: Callable[[], Awaitable[None]],
    read_only: ToolAnnotations,
) -> None:
    reads = EndpointReads(backend)

    @server.tool(annotations=read_only, structured_output=True)
    async def get_account_balance() -> dict[str, object]:
        """Get current balance, equity and margin values reported by FxServer."""
        await ensure_started()
        payload = await backend._require_client().get_account_balance()
        return _object(payload, "accountBalance")

    @server.tool(annotations=read_only, structured_output=True)
    async def get_account_currencies() -> dict[str, object]:
        """Get display and settlement currencies and the reported conversion settings.

        Returns a currency-only view of WebProxy account information.
        """
        await ensure_started()
        payload = _object(await reads.webproxy("accountInformation"), "accountInformation")
        return {key: payload[key] for key in ("displayCurr", "settleCurr", "convOp", "convRate")
                if key in payload}

    @server.tool(annotations=read_only, structured_output=True)
    async def get_contract_setting(contract: str) -> dict[str, object]:
        """Get settings for one exact account contract code."""
        await ensure_started()
        payload = await reads.webproxy("getContractSetting", contract=_market_contract(contract))
        return _object(payload, "getContractSetting")

    @server.tool(annotations=read_only, structured_output=True)
    async def get_cash_movements(
        begin_date: ReportDate, end_date: ReportDate, currency: Currency = "settle",
    ) -> list[dict[str, object]]:
        """List reported cash movements and their statuses for up to 31 report days."""
        params = _report_params(begin_date, end_date, currency)
        await ensure_started()
        return _records(await reads.webproxy("cashMovement", **params), "cashMovement")

    @server.tool(annotations=read_only, structured_output=True)
    async def get_statement_summary(
        begin_date: ReportDate, end_date: ReportDate, currency: Currency = "settle",
    ) -> dict[str, object]:
        """Get the broker's statement totals for up to 31 report days."""
        params = _report_params(begin_date, end_date, currency)
        await ensure_started()
        return _object(await reads.webproxy("statementSummary", **params), "statementSummary")

    @server.tool(annotations=read_only, structured_output=True)
    async def get_report_open_positions(
        end_date: ReportDate, currency: Currency = "settle",
    ) -> list[dict[str, object]]:
        """List open positions as reported for an end date. Use get_open_positions for now."""
        await ensure_started()
        payload = await reads.webproxy(
            "openPosition", endDate=end_date.isoformat(), currency=currency,
        )
        return _records(payload, "openPosition")

    @server.tool(annotations=read_only, structured_output=True)
    async def get_last_trade_streak() -> dict[str, object]:
        """Get the last reported consecutive trade count and P&L, if recorded."""
        await ensure_started()
        payload = _object(await reads.webproxy("lastConsecutiveTrade"), "lastConsecutiveTrade")
        if not isinstance(payload.get("exist"), bool):
            raise ApiError("lastConsecutiveTrade response did not report existence.")
        return {key: payload[key] for key in ("exist", "pnl", "tradeCount") if key in payload}

    @server.tool(annotations=read_only, structured_output=True)
    async def get_today_liquidations() -> list[dict[str, object]]:
        """List closures for the broker's current trading day."""
        await ensure_started()
        payload = _object(await reads.webproxy("getLiquidationToday"), "getLiquidationToday")
        return _records(payload.get("liquidations"), "getLiquidationToday")

    @server.tool(annotations=read_only, structured_output=True)
    async def get_liquidation_detail(liquidation_ref: str) -> dict[str, object]:
        """Get the broker's closure detail using a liquidation reference."""
        reference = liquidation_ref.strip()
        if not reference.isascii() or not reference.isdecimal():
            raise ValueError("liquidation_ref must be a numeric liquidation reference.")
        await ensure_started()
        return _object(
            await reads.webproxy("getLiquidationDetail", ref=reference), "getLiquidationDetail",
        )

    @server.tool(annotations=read_only, structured_output=True)
    async def get_chart_codes() -> dict[str, str]:
        """List the FxServer mapping of trading contracts to Chart Server instrument codes."""
        await ensure_started()
        return await reads.chart_codes()

    @server.tool(annotations=read_only, structured_output=True)
    async def get_chart_instruments() -> dict[str, str]:
        """List the contract-to-instrument mapping reported by Chart Server itself."""
        await ensure_started()
        payload = await reads.public(backend.settings.chart_server_url, "api/instrumentnames")
        return _mapping(payload, "instrumentnames")

    @server.tool(annotations=read_only, structured_output=True)
    async def get_chart_live_statistics(contract: str) -> dict[str, object]:
        """Get reported open, high and low values by Chart Server time window."""
        await ensure_started()
        return await reads.chart_instrument(contract, "live-statistics")

    @server.tool(annotations=read_only, structured_output=True)
    async def get_chart_open_price(contract: str) -> dict[str, object]:
        """Get the Chart Server's reported open price.

        This is a session/chart value, not a live bid/ask. If the chart endpoint
        returns 404, use get_latest_chart_bar or get_latest_quote when those
        values match the question instead of retrying the same request blindly.
        """
        await ensure_started()
        return await reads.chart_instrument(contract, "open-price")

    @server.tool(annotations=read_only, structured_output=True)
    async def get_latest_chart_bar(
        contract: str, period_type: ChartPeriod = 1,
    ) -> dict[str, object]:
        """Get the latest cached OHLC bar. It may still be forming."""
        await ensure_started()
        return await reads.chart_instrument(contract, f"getLastBar/{period_type}")

    @server.tool(annotations=read_only, structured_output=True)
    async def wait_for_position_update(
        wait_seconds: Annotated[int, Field(strict=True, ge=1, le=15)] = 5,
    ) -> dict[str, object]:
        """Wait for one PositionUpdate SSE notification for up to 15 seconds.

        On an event, reread account or position data. A timeout does not establish
        stream health or account state. Use get_execution_status to reconcile writes.
        """
        await ensure_started()
        event = await reads.next_position_update(wait_seconds)
        if event is None:
            return {"status": "NO_EVENT_OBSERVED", "affected_refs": []}
        return {"status": "UPDATE_OBSERVED", "affected_refs": sorted(event.affected_refs)}
