"""Offline MCP-boundary simulator, not evidence of a live backend or human approval."""

from __future__ import annotations

import json
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from mcp.types import CallToolResult

EXPECTED = {
    "success": ("round_trip_verified", 2, "ABSENT"),
    "missing_cleanup_reference": ("round_trip_verified", 2, "ABSENT"),
    "rejected": ("execution_rejected", 1, "ABSENT"),
    "unknown": ("execution_unresolved", 1, "ABSENT"),
    "cleanup_unknown": ("execution_unresolved", 2, "PRESENT"),
    "expired": ("expired_preparation", 0, "ABSENT"),
    "restart_missing": ("missing_execution_status", 1, "PRESENT"),
    "tool_error": ("missing_execution_status", 1, "ABSENT"),
    "stale_quote": ("quote_not_fresh", 0, "ABSENT"),
}
BINDING = {
    "environment": "unverified", "fingerprint": "a" * 64, "basis": "LOCAL_CREDENTIAL_CONTEXT",
}


class FixtureSessions:
    """Persist simulated executions across session restart; record calls for assertions."""

    def __init__(self, journal: Path, scenario: str = "success") -> None:
        if scenario not in EXPECTED:
            raise ValueError("Unknown fixture scenario")
        self.journal = journal
        self.scenario = scenario
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.connections = 0

    @asynccontextmanager
    async def connect(self):
        self.connections += 1
        yield FixtureSession(self)


class FixtureSession:
    def __init__(self, owner: FixtureSessions) -> None:
        self.owner = owner
        self.state = json.loads(owner.journal.read_text()) if owner.journal.exists() else {
            "executions": {}, "positions": [],
        }

    def save(self) -> None:
        self.owner.journal.parent.mkdir(parents=True, exist_ok=True)
        self.owner.journal.write_text(json.dumps(self.state), encoding="utf-8")

    async def call_tool(self, name: str, arguments: dict[str, Any]) -> CallToolResult:
        self.owner.calls.append((name, arguments.copy()))
        scenario = self.owner.scenario
        if name == "get_account_snapshot":
            payload = {
                "balance": {}, "positions": self.state["positions"],
                "orders": {"workingOrders": [], "executedOrders": [], "cancelledOrders": []},
            }
        elif name == "get_contract_settings":
            payload = [{"contractCode": "USDJPY", "tradable": True}]
        elif name == "get_latest_quote":
            payload = {
                "contract": "USDJPY", "bid": 150.0, "ask": 150.01,
                "price_tag_present": True,
                "freshness": {
                    "status": "STALE" if scenario == "stale_quote" else "FRESH",
                    "age_seconds": 0, "max_age_seconds": 30,
                },
            }
        elif name.startswith("prepare_"):
            cleanup = name == "prepare_liquidation"
            payload = {
                "intent_id": "fixture-cleanup" if cleanup else "fixture-buy",
                "confirmation_token": "fixture-confirmation",
                "operation": "liquidation" if cleanup else "market_order",
                "contract": "" if cleanup else "USDJPY", "amount": 1000,
                "side": None if cleanup else "BUY",
                "order_ref": arguments.get("order_ref"),
                "expires_at": time.time() + (-1 if scenario == "expired" else 300),
                "confirmation_required": True, "account_binding": BINDING,
                "request_hash": "b" * 64,
            }
            self.state.setdefault("intents", {})[payload["intent_id"]] = payload
            self.save()
        elif name.startswith("execute_"):
            cleanup = name == "execute_liquidation"
            if scenario == "tool_error" and not cleanup:
                return CallToolResult(content=[], isError=True)
            state = "EXECUTED"
            if not cleanup and scenario == "rejected":
                state = "REJECTED"
            if (not cleanup and scenario == "unknown") or (
                cleanup and scenario == "cleanup_unknown"
            ):
                state = "UNKNOWN"
            reference = None if state != "EXECUTED" else "fixture-position"
            if cleanup and scenario == "missing_cleanup_reference":
                reference = None
            payload = {
                "intent_id": arguments["intent_id"], "state": state,
                "operation": "liquidation" if cleanup else "market_order",
                "client_order_id": 2 if cleanup else 1,
                "reference": reference, "message": "Fixture result",
            }
            self.state["executions"][arguments["intent_id"]] = payload
            if state == "EXECUTED":
                if cleanup:
                    self.state["positions"] = [item for item in self.state["positions"]
                                               if item["ref"] != "fixture-position"]
                else:
                    self.state["positions"].append({
                        "ref": "fixture-position", "contractCode": "USDJPY",
                        "amount": 1000, "buyOrSell": True,
                    })
            self.save()
        elif name == "get_execution_status":
            payload = self.state["executions"].get(arguments["intent_id"])
            if scenario == "restart_missing" and self.owner.connections > 1:
                payload = None
        else:
            raise ValueError("Unexpected fixture tool")
        return CallToolResult(content=[], isError=False, structuredContent={"result": payload})
