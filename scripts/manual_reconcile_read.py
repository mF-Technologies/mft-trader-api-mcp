"""Read current demo state after an ambiguous manual execution check."""

from __future__ import annotations

import asyncio
import contextlib
import os
import sys
from pathlib import Path

from mcp import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client

ROOT = Path(__file__).resolve().parents[1]


async def run() -> None:
    environment = os.environ.copy()
    environment["PYTHONPATH"] = str(ROOT / "src")
    environment["TRADER_MCP_ENABLE_TRADING"] = "false"
    environment["TRADER_MCP_JOURNAL_PATH"] = str(ROOT / "runtime" / ".reconcile-read.json")
    server = StdioServerParameters(
        command=sys.executable,
        args=[
            "-c",
            (
                "import contextlib, logging, os; "
                "logging.disable(logging.CRITICAL); "
                "_stderr = open(os.devnull, 'w'); "
                "contextlib.redirect_stderr(_stderr).__enter__(); "
                "from trader_api_mcp.server import main; main()"
            ),
        ],
        cwd=ROOT,
        env=environment,
    )
    async with stdio_client(server) as (read, write), ClientSession(read, write) as session:
        await session.initialize()
        positions = await session.call_tool("get_open_positions", {})
        orders = await session.call_tool("get_working_orders", {})
        if positions.isError or orders.isError:
            print("RECONCILE status=read_error")
            return
        position_payload = positions.structuredContent or []
        raw_positions = (
            position_payload.get("result", position_payload.get("data", position_payload))
            if isinstance(position_payload, dict)
            else position_payload
        )
        if isinstance(raw_positions, dict):
            raw_positions = [raw_positions]
        if not isinstance(raw_positions, list):
            print(f"RECONCILE status=unexpected_position_shape type={type(raw_positions).__name__}")
            return
        contract_positions = [
            item
            for item in raw_positions
            if isinstance(item, dict)
            and str(item.get("contract", item.get("market", item.get("currency", ""))))
            .strip()
            .upper()
            == "USDJPY"
        ]
        order_payload = orders.structuredContent or {}
        working = order_payload.get("workingOrders", []) if isinstance(order_payload, dict) else []
        print(
            f"RECONCILE status=ok total_positions={len(raw_positions)} "
            f"USDJPY_positions={len(contract_positions)} working_orders={len(working)}"
        )
        for item in contract_positions:
            print("USDJPY_POSITION_KEYS=" + ",".join(sorted(str(key) for key in item)))
        for item in raw_positions:
            if isinstance(item, dict):
                identity = {
                    key: item.get(key)
                    for key in (
                        "contract",
                        "market",
                        "currency",
                        "contractCode",
                        "symbol",
                        "dealRef",
                        "orderRef",
                        "orderNo",
                        "amount",
                    )
                    if item.get(key) not in (None, "")
                }
                print(f"POSITION_SUMMARY={identity}")


if __name__ == "__main__":
    with contextlib.suppress(KeyboardInterrupt):
        asyncio.run(run())
