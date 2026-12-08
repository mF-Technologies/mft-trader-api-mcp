"""Run a read-only health check through the local MCP stdio boundary.

The check validates the connections needed by the first-phase read-only and
trading workflows. It never calls a prepare or execute tool and never places,
edits, or cancels an order.
"""

from __future__ import annotations

import argparse
import asyncio
import math
import os
import re
import sys
import tempfile
from pathlib import Path
from typing import Any

from mcp import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client

from .config import ConfigError, default_account_file, discover_account_file
from .onboarding import load_account_settings

_EXPECTED_QUOTE_WARNINGS = (
    "market closed",
    "market is closed",
    "no fresh quote",
    "stale quote",
    "quote is stale",
    "outside trading hours",
)


def _payload(result: Any) -> Any:
    if result.isError:
        message = " ".join(
            str(getattr(item, "text", "")) for item in (result.content or [])
        ).strip()
        raise RuntimeError(message or "MCP tool returned an error")
    if result.structuredContent is None:
        raise RuntimeError("MCP tool returned no structured content")
    return result.structuredContent


def _is_expected_quote_warning(message: str) -> bool:
    normalized = message.casefold()
    return any(marker in normalized for marker in _EXPECTED_QUOTE_WARNINGS)


def _records(payload: object, name: str) -> list[dict[str, Any]]:
    if isinstance(payload, dict) and ("result" in payload or "data" in payload):
        payload = payload.get("result", payload.get("data"))
    if not isinstance(payload, list) or not all(isinstance(item, dict) for item in payload):
        raise RuntimeError(f"{name} returned an unexpected response shape")
    return [dict(item) for item in payload]


def _failure_details(exc: Exception, *, quote_warning_ok: bool = False) -> tuple[str, str]:
    # Classify internally; never print backend messages, URLs or credential values.
    message = str(exc).casefold()
    match = re.search(r"\bhttp\s+(\d{3})\b", message)
    code = int(match[1]) if match else None
    if code in {401, 403}:
        return "error", "category=authentication"
    if code is not None:
        return (
            ("error", "category=transport") if code >= 500
            else ("error", f"category=api http_status={code}")
        )
    # The SDK boundary deliberately combines these causes without HTTP evidence.
    if "price agent authentication or connection request failed" in message:
        return "error", "category=authentication_or_transport"
    if any(word in message for word in (
        "unauthorized", "forbidden", "authentication", "token expired",
    )):
        return "error", "category=authentication"
    if isinstance(exc, OSError) or any(
        word in message for word in (
            "connection", "connected", "transport", "ssl", "timeout",
            "trader api request failed", "shared price stream stopped updating",
            "price update listener is unavailable",
        )
    ):
        return "error", "category=transport"
    if quote_warning_ok and _is_expected_quote_warning(message):
        return "warning", "category=data_unavailable market_state=UNKNOWN"
    return "error", "category=response"


def select_contract(contracts: list[dict[str, Any]], requested: str | None) -> str | None:
    if requested is None:
        return None
    for item in contracts:
        code = str(item.get("market", "")).strip().upper()
        if not re.fullmatch(r"[A-Z0-9_.-]{1,64}", code):
            continue
        if code == requested:
            return code
    return None


async def run(
    env_file: Path, *, contract: str | None = None, bar_count: int = 50,
    account_only: bool = False,
) -> int:
    contract = contract.strip().upper() if contract is not None else None
    if contract is not None and not re.fullmatch(r"[A-Z0-9_.-]{1,64}", contract):
        raise ConfigError("contract must be an exact API contract code (letters/digits/_.-).")
    if not 1 <= bar_count <= 1000:
        raise ConfigError("bar_count must be between 1 and 1000.")
    selected_file = env_file.expanduser().resolve()
    try:
        load_account_settings(selected_file)
    except (OSError, UnicodeError) as exc:
        raise ConfigError(
            "The selected configuration cannot be read; check encoding/access."
        ) from exc

    checks: list[tuple[str, str, str]] = []

    def record(name: str, status: str, details: str) -> None:
        checks.append((name, status, details))
        print(f"CHECK name={name} status={status} {details}")

    with tempfile.TemporaryDirectory(prefix="mcp-health-") as temp_dir:
        environment = {key: value for key, value in os.environ.items()
                       if key != "PYTHONPATH" and not key.startswith((
                           "TRADER_", "MCP_AI_", "TELEGRAM_", "OPENAI_",
                       ))}
        environment["TRADER_MCP_ENABLE_TRADING"] = "false"
        environment["TRADER_MCP_REQUIRE_CONFIRMATION"] = "true"
        environment["TRADER_MCP_JOURNAL_PATH"] = str(Path(temp_dir) / "journal.json")
        server_args = [
            "-c",
            (
                "import contextlib, logging, os; "
                "logging.disable(logging.CRITICAL); "
                "_stderr = open(os.devnull, 'w'); "
                "contextlib.redirect_stderr(_stderr).__enter__(); "
                "from trader_api_mcp.server import main; main()"
            ),
            "--read-only", "--journal-path", environment["TRADER_MCP_JOURNAL_PATH"],
        ]
        server_args.extend(["--env-file", str(selected_file)])
        server = StdioServerParameters(
            command=sys.executable,
            args=server_args,
            cwd=selected_file.parent,
            env=environment,
        )

        async with stdio_client(server) as (read, write), ClientSession(read, write) as session:
            await session.initialize()
            listed = await session.list_tools()
            required_tools = {
                "get_account_snapshot",
                "get_open_positions",
                "get_working_orders",
                "get_contract_settings",
                "get_trading_hours",
                "get_latest_quote",
                "get_historical_bars",
                "get_market_status",
            }
            if account_only:
                required_tools = {"get_account_snapshot"}
            available = {tool.name for tool in listed.tools}
            missing = sorted(required_tools - available)
            if missing:
                record("tool_surface", "error", f"missing={','.join(missing)}")
                return 1
            record("tool_surface", "ok", f"tools={len(available)}")

            async def check_tool(
                name: str, arguments: dict[str, Any], *, quote_warning_ok: bool = False
            ) -> Any | None:
                try:
                    async with asyncio.timeout(30):
                        return _payload(await session.call_tool(name, arguments))
                except Exception as exc:  # noqa: BLE001 - report each boundary separately
                    status, details = _failure_details(exc, quote_warning_ok=quote_warning_ok)
                    record(name, status, details)
                    return None

            account = await check_tool("get_account_snapshot", {})
            if account is not None:
                if (
                    not isinstance(account, dict)
                    or not isinstance(account.get("positions"), list)
                    or not isinstance(account.get("orders"), dict)
                ):
                    record("account", "error", "shape=unexpected")
                else:
                    record(
                        "account",
                        "ok",
                        f"positions={len(account['positions'])} "
                        f"order_groups={len(account['orders'])}",
                    )
            if account_only:
                return int(any(status == "error" for _, status, _ in checks))

            contracts_payload = await check_tool("get_contract_settings", {})
            target = None
            if contracts_payload is not None:
                try:
                    contracts = _records(contracts_payload, "Contract settings")
                except RuntimeError as exc:
                    record("contract", "error", f"message={exc}")
                else:
                    target = select_contract(contracts, contract)
                    if contract is None:
                        record("contract", "ok", f"count={len(contracts)}")
                        record("market_data", "skipped", "reason=no_contract_selected")
                    elif target is None:
                        record(
                            "contract",
                            "error",
                            f"requested={contract} available=false count={len(contracts)}",
                        )
                    else:
                        contract = target
                        record(
                            "contract",
                            "ok",
                            f"requested={contract} available=true "
                            "category=response",
                        )

            if target is not None:
                quote = await check_tool(
                    "get_latest_quote",
                    {"contract": contract},
                    quote_warning_ok=True,
                )
                if quote is not None:
                    required_quote_fields = {"contract", "bid", "ask", "price_tag_present"}
                    if not isinstance(quote, dict) or not required_quote_fields <= quote.keys():
                        record("quote", "error", "shape=unexpected")
                    else:
                        freshness = quote.get("freshness")
                        if not isinstance(freshness, dict) or freshness.get("status") not in {
                            "FRESH", "STALE", "UNKNOWN", "UNAVAILABLE",
                        }:
                            record("quote", "error", "freshness=missing_or_invalid")
                        else:
                            state = freshness["status"]
                            record(
                                "quote", "ok" if state == "FRESH" else "warning",
                                f"contract={contract} freshness={state} "
                                "market_state=UNKNOWN",
                            )

                bars = await check_tool(
                    "get_historical_bars",
                    {"contract": contract, "period_type": 1, "count": bar_count},
                )
                if bars is not None:
                    try:
                        if not isinstance(bars, dict):
                            raise RuntimeError(
                                "Historical bars returned an unexpected response shape"
                            )
                        bar_records = _records(bars.get("bars"), "Historical bars")
                        if not bar_records:
                            raise RuntimeError("No completed historical bars available")
                        freshness = bars.get("freshness")
                        if not isinstance(freshness, dict) or freshness.get("status") not in {
                            "FRESH", "STALE", "UNKNOWN", "UNAVAILABLE",
                        }:
                            raise RuntimeError("Historical bars freshness is missing or invalid")
                    except RuntimeError as exc:
                        record("historical_bars", "error", f"message={exc}")
                    else:
                        record(
                            "historical_bars",
                            "ok" if freshness["status"] == "FRESH" else "warning",
                            f"contract={contract} count={len(bar_records)} "
                            f"freshness={freshness['status']}",
                        )

                hours = await check_tool("get_trading_hours", {"contract": contract})
                if hours is not None:
                    try:
                        hour_records = _records(hours, "Trading hours")
                    except RuntimeError as exc:
                        record("trading_hours", "error", f"message={exc}")
                    else:
                        record(
                            "trading_hours",
                            "ok",
                            f"contract={contract} rows={len(hour_records)}",
                        )

            positions = await check_tool("get_open_positions", {})
            if positions is not None:
                try:
                    position_records = _records(positions, "Open positions")
                except RuntimeError as exc:
                    record("open_positions", "error", f"message={exc}")
                else:
                    record("open_positions", "ok", f"count={len(position_records)}")

            orders = await check_tool("get_working_orders", {})
            if orders is not None:
                if not isinstance(orders, dict):
                    record("working_orders", "error", "shape=unexpected")
                else:
                    record("working_orders", "ok", f"groups={len(orders)}")

    failed = sum(status == "error" for _, status, _ in checks)
    warnings = sum(status == "warning" for _, status, _ in checks)
    status = "error" if failed else "warning" if warnings else "ok"
    print(
        f"SUMMARY status={status} contract={contract} checks={len(checks)} "
        f"warnings={warnings} failed={failed} "
        f"scope={'account' if contract is None else 'account_and_market_data'}"
    )
    return 0 if failed == 0 else 1


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--env-file", type=Path,
        help="Use the same .env selected for your AI host; defaults to ~/.mft-trader-api/.env."
    )
    parser.add_argument(
        "--contract", help="Exact API code for market checks; omit for account checks only."
    )
    parser.add_argument("--bar-count", type=int, default=50)
    parser.add_argument("--timeout-seconds", type=float, default=120)
    args = parser.parse_args(argv)
    if not math.isfinite(args.timeout_seconds) or not 0 < args.timeout_seconds <= 600:
        parser.error("timeout-seconds must be finite, positive and at most 600.")

    async def bounded() -> int:
        async with asyncio.timeout(args.timeout_seconds):
            selected = args.env_file or discover_account_file() or default_account_file()
            return await run(selected, contract=args.contract, bar_count=args.bar_count)

    try:
        code = asyncio.run(bounded())
    except KeyboardInterrupt:
        parser.exit(130, "Health check interrupted; no complete result.\n")
    except ConfigError as exc:
        parser.exit(2, f"Configuration error: {exc}\n")
    except Exception as exc:
        _, details = _failure_details(exc)
        parser.exit(1, f"SUMMARY status=error {details}\n")
    raise SystemExit(code)


if __name__ == "__main__":
    main()
