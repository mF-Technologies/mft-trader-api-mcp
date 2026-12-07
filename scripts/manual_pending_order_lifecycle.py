"""Exercise opening pending orders through MCP against a demo account only.

Pass --execute to authorize four small pending orders, their edits and cleanup.
The selected .env is unchanged. Execution journals and a sanitized report are
retained under runtime so ambiguous writes remain inspectable after shutdown.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import math
import os
import sys
import time
from pathlib import Path
from typing import Any

from mcp import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client

from trader_api_mcp.models import OrderIntent
from trader_api_mcp.pending_orders import matches_pending_order

ROOT = Path(__file__).resolve().parents[1]


def records(payload: Any, group: str) -> list[dict[str, Any]]:
    if not isinstance(payload, dict) or not isinstance(payload.get(group), list):
        raise RuntimeError(f"Missing complete order group: {group}")
    result = payload[group]
    if not all(isinstance(record, dict) and valid_reference(record.get("ref"))
               for record in result):
        raise RuntimeError(f"Invalid order records: {group}")
    return result


def valid_reference(value: Any) -> bool:
    return (isinstance(value, str) and bool(value.strip())) or (
        type(value) is int and value > 0
    )


def order_refs(payload: Any) -> set[str]:
    return {str(record["ref"]) for group in (
        "workingOrders", "executedOrders", "cancelledOrders",
    ) for record in records(payload, group)}


def same_contract(record: dict[str, Any], contract: str) -> bool:
    return any(str(record.get(key, "")).strip().upper() == contract for key in (
        "contract", "market", "contractCode", "symbol", "currency",
    ))


def entry_price(quote: dict[str, Any], side: str, kind: str, decimals: int) -> float:
    market = float(quote["ask" if side == "BUY" else "bid"])
    distance = max(market * 0.02, 10 * 10 ** -decimals)
    below = (side == "BUY") == (kind == "LIMIT")
    price = round(market - distance if below else market + distance, decimals)
    if price <= 0:
        raise RuntimeError("Cannot construct a positive pending entry price")
    return price


def execution_arguments(intent: dict[str, Any], *, approved: bool = True) -> dict[str, Any]:
    return {
        "intent_id": intent["intent_id"],
        "confirmation_token": intent["confirmation_token"], "approved": approved,
    }


async def run(args: argparse.Namespace) -> int:
    from trader_api_mcp.config import Settings

    selected = args.env_file.expanduser().resolve()
    settings = Settings.from_env(env_file=selected)
    if (not args.execute or os.getenv("MCP_QA_CONFIRMED_DEMO", "").strip().lower() != "true"
            or not settings.enable_trading or not settings.require_confirmation):
        raise RuntimeError(
            "Requires --execute, independently confirmed demo account and confirmation"
        )
    if not math.isfinite(args.amount) or args.amount <= 0:
        raise RuntimeError("amount must be finite and positive")
    directory = ROOT / "runtime" / f"pending-qa-{time.time_ns()}"
    directory.mkdir(parents=True)
    environment = os.environ.copy()
    environment["PYTHONPATH"] = str(ROOT / "src")
    # Override only the task's process, never the selected account file.
    server = StdioServerParameters(
        command=sys.executable, cwd=ROOT, env=environment,
        args=["-c", (
            "import logging,sys; from pathlib import Path; from dataclasses import replace; "
            "logging.disable(logging.CRITICAL); "
            "from trader_api_mcp.config import Settings; "
            "from trader_api_mcp.server import create_server; "
            "s=Settings.from_env(env_file=Path(sys.argv[1])); "
            "s=replace(s,journal_path=sys.argv[2]); s.validate(); "
            "create_server(s).run()"
        ), str(selected), str(directory / "journal.json")],
    )
    checks: list[dict[str, Any]] = []
    owned: dict[str, dict[str, Any]] = {}
    unresolved_submissions: dict[str, dict[str, Any]] = {}
    cancel_intents: dict[str, dict[str, Any]] = {}
    created: set[str] = set()

    def record(name: str, ok: bool, **evidence: Any) -> None:
        item = {"check": name, "passed": ok, **evidence}
        checks.append(item)
        print(json.dumps(item), flush=True)
        (directory / "report.json").write_text(json.dumps(checks, indent=2), encoding="utf-8")

    async with stdio_client(server) as (read, write), ClientSession(read, write) as session:
        await session.initialize()

        async def call(name: str, arguments: dict[str, Any]) -> Any:
            result = await session.call_tool(name, arguments)
            if result.isError:
                # MCP messages contain validation/API errors, never print model or config payloads.
                message = " ".join(str(getattr(item, "text", "")) for item in result.content)
                raise RuntimeError(f"{name}: {message}")
            if not isinstance(result.structuredContent, dict):
                raise RuntimeError(f"{name}: missing structured output")
            if name in {"get_order_detail", "get_execution_status"}:
                if "result" not in result.structuredContent:
                    raise RuntimeError(f"{name}: missing record")
                payload = result.structuredContent.get("result")
                if name == "get_execution_status" and payload is None:
                    return None
                if not isinstance(payload, dict):
                    raise RuntimeError(f"{name}: missing record")
                return payload
            return result.structuredContent

        def retain_submission(intent: dict[str, Any], result: Any) -> None:
            intent_id = intent["intent_id"]
            if not isinstance(result, dict) or result.get("intent_id") != intent_id:
                return
            if result.get("operation") != "pending_order":
                return
            if result.get("state") == "REJECTED":
                unresolved_submissions.pop(intent_id, None)
                return
            if result.get("state") != "EXECUTED" or not valid_reference(result.get("reference")):
                return
            reference = str(result["reference"])
            if reference in baseline:
                return
            if reference in created:
                # A cached earlier execution cannot resolve an ambiguous duplicate attempt.
                return
            created.add(reference)
            owned[reference] = intent
            unresolved_submissions.pop(intent_id, None)

        async def expect_rejection(
            name: str, arguments: dict[str, Any], check: str, expected_error: str,
            intent: dict[str, Any] | None = None,
        ) -> None:
            if intent is not None:
                unresolved_submissions[intent["intent_id"]] = intent
            result = await session.call_tool(name, arguments)
            message = " ".join(str(getattr(item, "text", "")) for item in result.content).strip()
            matched = result.isError and (
                message == expected_error or message.endswith(f": {expected_error}")
            )
            if intent is not None:
                # An error response alone cannot prove that a mutation was blocked.
                if not result.isError:
                    retain_submission(intent, result.structuredContent)
                status = await call("get_execution_status", {"intent_id": intent["intent_id"]})
                retain_submission(intent, status)
                matched = matched and status is None
                if matched:
                    unresolved_submissions.pop(intent["intent_id"], None)
            record(check, matched, **({"error": message} if result.isError else {}))
            if not matched:
                raise RuntimeError(f"{check}: expected rejection was not confirmed")

        async def reconcile(result: dict[str, Any]) -> dict[str, Any]:
            for _ in range(3):
                if result.get("state") != "UNKNOWN":
                    break
                await asyncio.sleep(2)
                status = await call("get_execution_status", {"intent_id": result["intent_id"]})
                if status is None:
                    break
                if status.get("intent_id") != result["intent_id"]:
                    raise RuntimeError("Execution status does not match the requested intent")
                result = status
            return result

        async def cancel(reference: str) -> bool:
            state = await call("get_working_orders", {})
            order_refs(state)
            working = [item for item in records(state, "workingOrders")
                       if str(item["ref"]) == reference]
            cancelled = any(str(item["ref"]) == reference
                            for item in records(state, "cancelledOrders"))
            if cancelled:
                if working:
                    record("cleanup", False, reference=reference, reason="conflicting_order_state")
                    return False
                record("cleanup", True, reference=reference, evidence="cancelled_order_record")
                return True
            if not working or not same_contract(working[0], args.contract):
                record("cleanup", False, reference=reference, reason="not_working_or_mismatch")
                return False
            if reference in cancel_intents:
                result = await call("get_execution_status", {
                    "intent_id": cancel_intents[reference]["intent_id"],
                })
            else:
                intent = await call("prepare_cancel_order", {
                    "order_ref": reference, "comment": "MCP pending lifecycle QA cleanup",
                })
                cancel_intents[reference] = intent
                result = await call("execute_cancel_order", execution_arguments(intent))
            if not isinstance(result, dict):
                record("cleanup", False, reference=reference, reason="missing_execution_status")
                return False
            result = await reconcile(result)
            for _ in range(4):
                state = await call("get_working_orders", {})
                cancelled = any(str(item["ref"]) == reference
                                for item in records(state, "cancelledOrders"))
                present = any(str(item["ref"]) == reference
                              for item in records(state, "workingOrders"))
                if cancelled and not present:
                    record("cleanup", True, reference=reference,
                           state=result["state"], evidence=result["confirmation_evidence"])
                    detail = await call("get_order_detail", {
                        "order_ref": reference, "order_type": 3,
                    })
                    record("cancelled-order-terms", matches_pending_order(
                        detail, OrderIntent.model_validate(owned[reference]),
                    ), reference=reference,
                           expected_limit_or_stop=owned[reference]["details"]["limitOrStop"],
                           actual_limit_or_stop=detail.get("limitOrStop"))
                    return True
                await asyncio.sleep(2)
            record("cleanup", False, reference=reference, state=result["state"])
            return False

        before = await call("get_working_orders", {})
        baseline = order_refs(before)
        positions = await call("get_open_positions", {})
        if not isinstance(positions, dict) or not isinstance(positions.get("result"), list):
            raise RuntimeError("Unexpected position snapshot")
        if any(same_contract(item, args.contract) for item in positions["result"]) or any(
            same_contract(item, args.contract) for item in records(before, "workingOrders")
        ):
            raise RuntimeError("Selected contract has an existing position or working order")
        contracts = await call("get_contract_settings", {})
        contract = next(item for item in contracts["result"]
                        if same_contract(item, args.contract))
        decimals = int(contract["decimalPlace"])
        try:
            for side, kind in (("BUY", "LIMIT"), ("SELL", "LIMIT"),
                               ("BUY", "STOP"), ("SELL", "STOP")):
                if args.case and args.case != f"{side}-{kind}":
                    continue
                quote = await call("get_latest_quote", {"contract": args.contract})
                price = entry_price(quote, side, kind, decimals)
                distance = round(max(price * 0.01, 10 * 10 ** -decimals), decimals)
                prepared_args = {
                    "contract": args.contract, "amount": args.amount,
                    "side": side, "order_type": kind, "price": price, "good_till": 2,
                    "take_profit_price": round(price + (distance if side == "BUY" else -distance),
                                               decimals),
                    "stop_loss_price": round(price + (-distance if side == "BUY" else distance),
                                             decimals),
                }
                label = f"{side}-{kind}"
                invalid_args = dict(prepared_args, price=0)
                await expect_rejection("prepare_pending_order", invalid_args, "invalid-price",
                                       "price must be a finite number greater than zero.")
                intent = await call("prepare_pending_order", prepared_args)
                print(json.dumps({"approval": label, **prepared_args}), flush=True)
                await expect_rejection("execute_pending_order", execution_arguments(
                    intent, approved=False,
                ), "missing-approval", "Explicit user approval is required before execution.",
                                       intent)
                await expect_rejection("execute_pending_order", {
                    **execution_arguments(intent), "confirmation_token": "incorrect-qa-token",
                }, "wrong-confirmation-token",
                    "The confirmation token does not match the prepared operation.", intent)
                unresolved_submissions[intent["intent_id"]] = intent
                result = await reconcile(await call("execute_pending_order",
                                                    execution_arguments(intent)))
                retain_submission(intent, result)
                reference = result.get("reference")
                record("submission", result.get("state") == "EXECUTED", case=label,
                       state=result.get("state"), reference=reference,
                       evidence=result.get("confirmation_evidence"), details=result.get("details"))
                if (intent["intent_id"] in unresolved_submissions
                        or result["state"] != "EXECUTED"
                        or not valid_reference(reference)):
                    raise RuntimeError("Submission unresolved or reference conflicts with baseline")
                reference = str(reference)
                state = await call("get_working_orders", {})
                new_working = [item for item in records(state, "workingOrders")
                               if str(item["ref"]) == reference]
                if not new_working or not same_contract(new_working[0], args.contract):
                    raise RuntimeError("Submitted order not confirmed working for this contract")
                unresolved_submissions[intent["intent_id"]] = intent
                duplicate = await call("execute_pending_order", execution_arguments(intent))
                retain_submission(intent, duplicate)
                duplicate_snapshot = await call("get_working_orders", {})
                duplicate_matches = (
                    duplicate.get("state") == "EXECUTED"
                    and duplicate.get("intent_id") == intent["intent_id"]
                    and duplicate.get("operation") == "pending_order"
                    and duplicate.get("reference") == reference
                    and duplicate.get("client_order_id") == result.get("client_order_id")
                    and order_refs(duplicate_snapshot) - baseline == created
                )
                record("duplicate-execute", duplicate_matches, case=label, reference=reference,
                       duplicate_reference=duplicate.get("reference"), state=duplicate.get("state"))
                if not duplicate_matches:
                    raise RuntimeError("Duplicate execution mismatch; stopping further submissions")
                unresolved_submissions.pop(intent["intent_id"], None)
                detail = await call("get_order_detail", {"order_ref": reference, "order_type": 1})
                record("order-detail", matches_pending_order(
                    detail, OrderIntent.model_validate(intent),
                ), case=label, reference=reference,
                       expected_limit_or_stop=intent["details"]["limitOrStop"],
                       actual_limit_or_stop=detail.get("limitOrStop"))
                new_price = round(price + (-distance / 2 if side == "BUY" else distance / 2),
                                  decimals)
                edit = await call("prepare_edit_order", {
                    "order_ref": reference, "price": new_price,
                })
                edited = await reconcile(await call(
                    "execute_edit_order", execution_arguments(edit),
                ))
                detail = await call("get_order_detail", {"order_ref": reference, "order_type": 1})
                record("edit", edited["state"] == "EXECUTED"
                       and detail.get("requestPrice") == new_price, case=label,
                       state=edited["state"], evidence=edited["confirmation_evidence"],
                       details=edited.get("details"), request={"path": "editOrder", "body": {
                           **edit["details"], "clientOrderId": edited.get("client_order_id"),
                       }})
                if edited["state"] == "EXECUTED" and detail.get("requestPrice") == new_price:
                    owned[reference] = {**intent, "details": {**intent["details"],
                                                             "price": new_price}}
                if not await cancel(reference):
                    raise RuntimeError("Cancellation not confirmed; stopping further submissions")
                del owned[reference]
            quote = await call("get_latest_quote", {"contract": args.contract})
            expired = await call("prepare_pending_order", {
                "contract": args.contract, "amount": args.amount, "side": "BUY",
                "order_type": "LIMIT", "price": entry_price(quote, "BUY", "LIMIT", decimals),
                "ttl_seconds": 30,
            })
            await asyncio.sleep(max(0, expired["expires_at"] - time.time()) + 1)
            await expect_rejection("execute_pending_order", execution_arguments(expired),
                                   "expired-approval",
                                   "pending_order intent has expired; prepare a new operation.",
                                   expired)
        except Exception as error:
            record("lifecycle-error", False, error=str(error))
        finally:
            for intent in list(unresolved_submissions.values()):
                try:
                    status = await call("get_execution_status", {"intent_id": intent["intent_id"]})
                    if status is not None:
                        retain_submission(intent, await reconcile(status))
                except Exception as error:
                    record("submission-reconciliation-error", False,
                           intent_id=intent["intent_id"], error=str(error))
            for reference in list(owned):
                try:
                    if await cancel(reference):
                        del owned[reference]
                except Exception as error:
                    record("cleanup-error", False, reference=reference, error=str(error))
        after = await call("get_working_orders", {})
        extra_working = [str(item["ref"]) for item in records(after, "workingOrders")
                         if str(item["ref"]) not in baseline]
        after_positions = await call("get_open_positions", {})
        record("final-account-state", not extra_working and not owned and not unresolved_submissions
               and not any(same_contract(item, args.contract)
                           for item in after_positions["result"]),
               new_working_orders=extra_working, unresolved_test_orders=list(owned),
               unresolved_submission_intents=list(unresolved_submissions))
    passed = all(item["passed"] for item in checks)
    print(f"SUMMARY passed={passed} checks={len(checks)} report={directory / 'report.json'}")
    return 0 if passed else 1


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--env-file", type=Path, default=ROOT / ".env")
    parser.add_argument("--contract", default="USDJPY")
    parser.add_argument("--amount", type=float, default=10)
    parser.add_argument("--execute", action="store_true")
    parser.add_argument("--case", choices=["BUY-LIMIT", "SELL-LIMIT", "BUY-STOP", "SELL-STOP"])
    args = parser.parse_args()
    args.contract = args.contract.strip().upper()
    with contextlib.suppress(KeyboardInterrupt):
        raise SystemExit(asyncio.run(run(args)))
