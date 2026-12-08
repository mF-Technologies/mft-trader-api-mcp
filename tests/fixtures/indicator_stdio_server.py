"""Offline protocol fixture; uses real calculation, never connects to an account."""

import time
from unittest.mock import AsyncMock

from trader_api_mcp.backend import TraderBackend
from trader_api_mcp.market_data import assess_bars
from trader_api_mcp.server import create_server
from trader_api_mcp.trader_client import PERIOD_DURATION, ApiError


async def history(self, contract, period_type, count):
    if contract == "EUR":
        raise ApiError("Fixture missing chart mapping")
    seconds = int(PERIOD_DURATION[period_type].total_seconds())
    end = int(time.time() // seconds) * seconds
    bars = [
        dict(
            time_ms=(end - (count - i) * seconds) * 1000,
            open=i + 10,
            high=i + 11,
            low=i + 9,
            close=i + 10,
        )
        for i in range(count)
    ]
    return assess_bars(contract, period_type, count, bars, now=time.time(), grace_seconds=30)


TraderBackend.start = AsyncMock()
TraderBackend.historical_bars = history
create_server().run(transport="stdio")
