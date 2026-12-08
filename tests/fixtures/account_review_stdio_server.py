"""Real review tools with synthetic transport; no credentials, quotes or mutations."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

from trader_api_mcp.backend import TraderBackend
from trader_api_mcp.server import create_server
from trader_api_mcp.trader_client import ApiError


async def start(self):
    self._client = SimpleNamespace(
        get_account_balance=AsyncMock(return_value={"balance": -10, "equity": 0}),
    )
    self._review_count = 0


async def request(self, method, base, endpoint, params=None):
    if method != "GET":
        raise AssertionError("Read-only review dispatched a mutation.")
    if endpoint == "getPositionToday":
        self._review_count += 1
        payload = {"positions": [dict(ref=1, contract="USDJPY", buySell=True,
                                     price=150, amount=1000, accPL=-10)]
                   if self._review_count == 1 else []}
    elif endpoint == "getOrderToday":
        payload = {"workingOrders": [], "executedOrders": [], "cancelledOrders": []}
    elif endpoint == "executedOrder":
        payload = [dict(ref=1, type="market", newLiq="New", tranDate="2026-10-01",
                        contractCode="USDJPY", commission=0, rate=150, buySellType=True,
                        buyAmount=1000, sellAmount=0, executionTime="2026-10-01T10:00:00Z")]
    elif endpoint == "liquidation":
        raise ApiError("synthetic-private-token", status_code=503)
    else:
        raise AssertionError("Unexpected source")
    return SimpleNamespace(json=lambda: payload)


async def close(self):
    if self._price_session is not None or self._journal_path.exists():
        raise AssertionError("Review must not start a quote session or write a journal.")


TraderBackend.start = start
TraderBackend.close = close
TraderBackend._authenticated_request = request
TraderBackend._webproxy_base = lambda self: "https://example.invalid/api"
create_server().run(transport="stdio")
