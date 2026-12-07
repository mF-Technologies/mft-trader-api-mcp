"""Synthetic stdio health responses for installed-artifact QA; no network calls."""

from __future__ import annotations

import argparse
from pathlib import Path

from mcp.server.fastmcp import FastMCP

from trader_api_mcp.onboarding import load_account_settings

parser = argparse.ArgumentParser()
parser.add_argument("--env-file", type=Path, required=True)
parser.add_argument("--read-only", action="store_true", required=True)
parser.add_argument("--journal-path", required=True)
args = parser.parse_args()
settings = load_account_settings(args.env_file)
assert not settings.enable_trading
server = FastMCP("synthetic-package-health")


@server.tool()
def get_account_snapshot() -> dict[str, object]:
    return {"positions": [], "orders": {}}


@server.tool()
def get_contract_settings() -> list[dict[str, object]]:
    return [{"market": "USDJPY", "tradable": True}]


@server.tool()
def get_latest_quote(contract: str) -> dict[str, object]:
    assert contract == "USDJPY"
    return {"contract": contract, "bid": 150, "ask": 150.01, "price_tag_present": True,
            "freshness": {"status": "FRESH"}}


@server.tool()
def get_historical_bars(contract: str, period_type: int, count: int) -> dict[str, object]:
    assert contract == "USDJPY" and period_type == 1 and count == 50
    return {"bars": [{"time_ms": 1, "close": 150}], "freshness": {"status": "FRESH"}}


@server.tool()
def get_trading_hours(contract: str) -> list[dict[str, object]]:
    return []


@server.tool()
def get_market_status(contract: str) -> dict[str, object]:
    return {"market_state": "UNKNOWN"}


@server.tool()
def get_open_positions() -> list[dict[str, object]]:
    return []


@server.tool()
def get_working_orders() -> dict[str, object]:
    return {}


if __name__ == "__main__":
    server.run(transport="stdio")
