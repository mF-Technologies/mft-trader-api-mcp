"""Exercise the real risk tool through stdio using synthetic read-only sources."""

import time
from unittest.mock import AsyncMock

from trader_api_mcp.backend import TraderBackend
from trader_api_mcp.models import ExposureSummary, Freshness, Quote, RiskSummary
from trader_api_mcp.server import create_server


async def quote(self, contract):
    return Quote(
        contract=contract,
        bid=115,
        ask=115.05,
        price_tag_present=True,
        freshness=Freshness(
            status="FRESH",
            timestamp_ms=int(time.time() * 1000),
            max_age_seconds=30,
            timestamp_basis="LOCAL_RECEIVE_TIME",
        ),
    )


async def portfolio(self):
    return RiskSummary(
        account_binding=self._account_binding,
        sources={},
        account_metrics={},
        reported_currencies={},
        open_positions=ExposureSummary(status="COMPLETE", record_count=0),
        working_orders=ExposureSummary(status="COMPLETE", record_count=0),
        limitations=[],
    )


TraderBackend.start = AsyncMock()
TraderBackend.contract_settings = AsyncMock(
    return_value=[
        dict(
            market="USDJPY",
            category=0,
            baseCurr="USD",
            counterCurr="JPY",
            enabled=True,
            tradable=True,
            contractSize=100000,
            minTradeLot=0.01,
            minLotIncrementUnit=0.01,
            maxLotPerTrade=10,
            maxOrderLot=10,
            tradeLimitLot=10,
            maxNetOpenPositionLot=10,
        )
    ]
)
TraderBackend.latest_quote = quote
TraderBackend.risk_summary = portfolio
create_server().run(transport="stdio")
