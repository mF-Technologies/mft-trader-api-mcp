"""Run a safe live smoke test through the local MCP stdio server.

This exercises the same client boundary an MCP host uses. It deliberately
stops after preparation and never calls a mutation tool.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import sys
import tempfile
from pathlib import Path

from mcp import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client

ROOT = Path(__file__).resolve().parents[1]


def _items(payload: object) -> list[dict[str, object]]:
    if isinstance(payload, dict):
        payload = payload.get("result", payload.get("data", payload))
    if isinstance(payload, dict):
        payload = [payload]
    return [item for item in payload if isinstance(item, dict)] if isinstance(payload, list) else []


async def run() -> None:
    contract = os.getenv("MCP_SMOKE_CONTRACT", "LLG").strip().upper()
    configured_amount = os.getenv("MCP_SMOKE_AMOUNT", "")

    with tempfile.TemporaryDirectory(prefix="mcp-smoke-") as temp_dir:
        environment = os.environ.copy()
        environment["PYTHONPATH"] = str(ROOT / "src")
        environment["TRADER_MCP_JOURNAL_PATH"] = str(Path(temp_dir) / "journal.json")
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
            listed = await session.list_tools()
            tool_names = {tool.name for tool in listed.tools}
            print(f"HOST_CONNECTED tools={len(tool_names)}")

            account = await session.call_tool("get_account_snapshot", {})
            if account.isError:
                print("READ_ACCOUNT status=error")
                return
            account_payload = account.structuredContent or {}
            print(
                "READ_ACCOUNT status=ok "
                f"positions={len(account_payload.get('positions', []))} "
                f"order_groups={len(account_payload.get('orders', {}))}"
            )

            contracts_result = await session.call_tool("get_contract_settings", {})
            if contracts_result.isError:
                print("READ_CONTRACTS status=error")
                return
            contracts = _items(contracts_result.structuredContent)
            target = next(
                (
                    item
                    for item in contracts
                    if str(item.get("market", "")).strip().upper() == contract
                ),
                None,
            )
            if target is None:
                print(f"READ_CONTRACTS status=error contract={contract} available=false")
                return
            print(
                f"READ_CONTRACTS status=ok count={len(contracts)} contract={contract} "
                f"tradable={target.get('tradable', 'unknown')}"
            )

            quote = await session.call_tool("get_latest_quote", {"contract": contract})
            if quote.isError:
                print(f"READ_QUOTE status=error contract={contract}")
                return
            quote_payload = quote.structuredContent or {}
            if quote_payload.get("freshness", {}).get("status") != "FRESH":
                print(f"READ_QUOTE status=warning contract={contract} freshness=not_fresh")
                return
            print(
                f"READ_QUOTE status=ok contract={quote_payload.get('contract')} "
                f"bid_present={'bid' in quote_payload} ask_present={'ask' in quote_payload} "
                f"tag_present={quote_payload.get('price_tag_present')}"
            )

            amount = float(configured_amount) if configured_amount else max(
                float(target.get("minTradeLot") or 0) * float(target.get("contractSize") or 1),
                1.0,
            )
            prepared = await session.call_tool(
                "prepare_market_order",
                {"contract": contract, "amount": amount, "side": "BUY", "ttl_seconds": 120},
            )
            if prepared.isError:
                print(f"PREPARE status=error contract={contract} amount={amount:g}")
                return
            intent = prepared.structuredContent or {}
            print(
                f"PREPARE status=ok operation={intent.get('operation')} "
                f"contract={intent.get('contract')} amount={intent.get('amount')} "
                f"confirmation_required={intent.get('confirmation_required')} "
                f"confirmation_token_present={bool(intent.get('confirmation_token'))}"
            )
            print("EXECUTE called=false")


if __name__ == "__main__":
    with contextlib.suppress(KeyboardInterrupt):
        asyncio.run(run())
