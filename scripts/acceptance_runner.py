"""Bounded MCP round-trip QA. Fixtures and console approval are not native-host evidence."""

from __future__ import annotations

import argparse
import asyncio
import json
import math
import os
import sys
import time
from collections.abc import Callable
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from anyio import BrokenResourceError, ClosedResourceError, EndOfStream
from mcp.shared.exceptions import McpError
from mcp.types import CallToolResult

from trader_api_mcp.models import AccountSnapshot, ExecutionResult, OrderIntent, Quote

REPORT_TYPE = "TRADER_MCP_ACCEPTANCE_REPORT"


class CheckFailed(RuntimeError):
    """A sanitized classification; never include raw tool output or approval material."""


class AccountContextChanged(CheckFailed):
    """Further reads cannot establish the original account's position state."""


class ToolTransportFailed(CheckFailed):
    """Keep only allowlisted diagnostic metadata, never exception text or arguments."""

    def __init__(self, tool: str, error: Exception) -> None:
        super().__init__("tool_transport_error")
        allowed_tools = {
            "get_account_snapshot", "get_contract_settings", "get_latest_quote",
            "prepare_market_order", "execute_market_order", "get_execution_status",
            "prepare_liquidation", "execute_liquidation",
        }
        self.tool = tool if tool in allowed_tools else "other"
        self.error_type = next((
            label for cls, label in (
                (TimeoutError, "TimeoutError"),
                (BrokenPipeError, "BrokenPipeError"),
                (ConnectionResetError, "ConnectionResetError"),
                (ConnectionRefusedError, "ConnectionRefusedError"),
                (ConnectionError, "ConnectionError"),
                (EOFError, "EOFError"),
                (OSError, "OSError"),
                (EndOfStream, "EndOfStream"),
                (ClosedResourceError, "ClosedResourceError"),
                (BrokenResourceError, "BrokenResourceError"),
                (McpError, "McpError"),
                (ExceptionGroup, "ExceptionGroup"),
            ) if isinstance(error, cls)
        ), "other_exception")


def validate_report_destination(output: Path, env_file: Path | None) -> None:
    """Only replace reports produced by this runner, never account input files."""
    output = output.expanduser().resolve()
    protected = [Path("runtime/mcp-executions.json").resolve()]
    if env_file is not None:
        from dotenv import dotenv_values

        selected = env_file.expanduser().resolve()
        protected.append(selected)
        if selected.is_file():
            values = dotenv_values(selected, interpolate=False, encoding="utf-8-sig")
            journal = (values.get("TRADER_MCP_JOURNAL_PATH") or "").strip()
            protected.append(
                (selected.parent / (journal or "runtime/mcp-executions.json")).resolve()
            )
    if output.suffix.lower() != ".json" or any(
        output == item or (output.exists() and item.exists() and output.samefile(item))
        for item in protected
    ):
        raise CheckFailed("report_destination_is_protected")
    if output.exists():
        try:
            previous = json.loads(output.read_text(encoding="utf-8"))
        except (OSError, ValueError) as error:
            raise CheckFailed("report_destination_is_not_an_acceptance_report") from error
        if not isinstance(previous, dict) or previous.get("report_type") != REPORT_TYPE:
            raise CheckFailed("report_destination_is_not_an_acceptance_report")


def tool_payload(result: CallToolResult) -> Any:
    if result.isError:
        raise CheckFailed("tool_error")
    payload = result.structuredContent
    if isinstance(payload, dict) and set(payload) == {"result"}:
        return payload["result"]
    return payload


def validate_preparation(
    result: CallToolResult, *, operation: str, contract: str, amount: float,
    order_ref: str | None = None, binding: dict[str, Any] | None = None,
) -> OrderIntent:
    payload = tool_payload(result)
    if not isinstance(payload, dict):
        raise CheckFailed("invalid_preparation")
    try:
        intent = OrderIntent.model_validate(payload)
    except ValueError as error:
        raise CheckFailed("invalid_preparation") from error
    if intent.operation != operation or intent.amount != amount:
        raise CheckFailed("prepared_request_mismatch")
    if operation == "market_order":
        if intent.contract != contract or intent.side != "BUY" or intent.order_ref is not None:
            raise CheckFailed("prepared_request_mismatch")
    elif operation == "liquidation":
        if (
            intent.contract not in {"", contract} or intent.order_ref != order_ref
            or intent.side is not None
        ):
            raise CheckFailed("prepared_request_mismatch")
    else:
        raise CheckFailed("unsupported_operation")
    if (
        not intent.intent_id or not intent.confirmation_token
        or payload.get("confirmation_required") is not True or intent.request_hash is None
        or intent.account_binding is None or intent.account_binding.environment != "unverified"
    ):
        raise CheckFailed("invalid_approval_binding")
    if binding is not None and intent.account_binding.model_dump() != binding:
        raise AccountContextChanged("account_binding_mismatch")
    if not math.isfinite(intent.expires_at) or intent.expires_at <= time.time():
        raise CheckFailed("expired_preparation")
    return intent


def reference(record: dict[str, Any]) -> str:
    values = [str(record[key]).strip() for key in ("ref", "dealRef", "orderNo")
              if (isinstance(record.get(key), str) and record[key].strip())
              or (type(record.get(key)) is int and record[key] > 0)]
    if not values or len(set(values)) != 1:
        raise CheckFailed("invalid_position_reference")
    return values[0]


def same_contract(record: dict[str, Any], contract: str) -> bool:
    values = [str(record[key]).strip() for key in (
        "contractCode", "contract", "market", "currency", "symbol",
    ) if record.get(key) not in (None, "")]
    if not values or len(set(values)) != 1:
        raise CheckFailed("invalid_contract_record")
    return values[0] == contract


class RoundTrip:
    def __init__(
        self, connect: Callable, approve: Callable, *, contract: str, amount: float,
        approval_channel: str, poll_seconds: float,
    ) -> None:
        self.connect, self.approve = connect, approve
        self.contract, self.amount = contract, amount
        self.poll_seconds = poll_seconds
        self.owned_ref: str | None = None
        self.baseline_positions: set[str] = set()
        self.baseline_orders: set[str] = set()
        self.stage = "preflight"
        self.report: dict[str, Any] = {
            "status": "UNVERIFIED", "reason": "not_started", "position": "UNKNOWN",
            "next_action": "INSPECT_REPORT", "approval_channel": approval_channel,
            "native_host_approval": "UNVERIFIED", "ai_tool_selection": "UNVERIFIED",
            "coverage": "MCP_BOUNDARY_FIXTURE" if approval_channel == "FIXTURE"
            else "DEMO_STDIO_CONSOLE", "checks": [],
        }

    async def call(self, session: Any, name: str, args: dict[str, Any]) -> CallToolResult:
        try:
            async with asyncio.timeout(45):
                return await session.call_tool(name, args)
        except Exception as error:
            raise ToolTransportFailed(name, error) from None

    async def snapshot(self, session: Any) -> AccountSnapshot:
        payload = tool_payload(await self.call(session, "get_account_snapshot", {}))
        try:
            snapshot = AccountSnapshot.model_validate(payload)
        except ValueError as error:
            raise CheckFailed("invalid_account_snapshot") from error
        if any(group not in snapshot.orders for group in (
            "workingOrders", "executedOrders", "cancelledOrders",
        )):
            raise CheckFailed("incomplete_order_snapshot")
        refs = [reference(item) for item in snapshot.positions]
        if len(set(refs)) != len(refs):
            raise CheckFailed("duplicate_position_reference")
        for item in snapshot.positions + snapshot.orders["workingOrders"]:
            same_contract(item, self.contract)
            reference(item)
        return snapshot

    async def quote(self, session: Any) -> None:
        payload = tool_payload(await self.call(session, "get_latest_quote", {
            "contract": self.contract,
        }))
        try:
            quote = Quote.model_validate(payload)
        except ValueError as error:
            raise CheckFailed("invalid_quote") from error
        if quote.contract != self.contract or not (
            math.isfinite(quote.bid) and math.isfinite(quote.ask) and 0 < quote.bid <= quote.ask
        ):
            raise CheckFailed("invalid_quote")
        if quote.freshness.status != "FRESH":
            raise CheckFailed("quote_not_fresh")
        age, maximum = quote.freshness.age_seconds, quote.freshness.max_age_seconds
        if age is None or maximum is None or not (
            math.isfinite(age) and math.isfinite(maximum) and 0 <= age <= maximum and maximum > 0
        ):
            raise CheckFailed("quote_not_fresh")

    def passed(self) -> None:
        self.report["checks"].append({"check": self.stage, "status": "PASS"})

    def validate_execution(self, result: CallToolResult, intent: OrderIntent) -> ExecutionResult:
        payload = tool_payload(result)
        if payload is None:
            raise CheckFailed("missing_execution_status")
        try:
            execution = ExecutionResult.model_validate(payload)
        except ValueError as error:
            raise CheckFailed("invalid_execution_status") from error
        if execution.intent_id != intent.intent_id or execution.operation != intent.operation:
            raise AccountContextChanged("execution_binding_mismatch")
        if execution.next_safe_action == "MANUAL_REVIEW":
            raise AccountContextChanged("execution_requires_manual_review")
        if execution.state == "EXECUTED" and (
            type(execution.client_order_id) is not int or execution.client_order_id <= 0
        ):
            raise CheckFailed("missing_client_order_id")
        return execution

    async def status(
        self, session: Any, intent: OrderIntent, previous: ExecutionResult | None = None,
    ) -> ExecutionResult:
        for attempt in range(3):
            execution = self.validate_execution(await self.call(session, "get_execution_status", {
                "intent_id": intent.intent_id,
            }), intent)
            if previous and previous.client_order_id is not None and (
                execution.client_order_id != previous.client_order_id
            ):
                raise CheckFailed("client_order_id_changed")
            if previous and previous.state == "EXECUTED" and (
                execution.state != "EXECUTED" or execution.reference != previous.reference
            ):
                raise CheckFailed("execution_changed_after_restart")
            previous = execution
            if execution.state == "REJECTED":
                raise CheckFailed("execution_rejected")
            if execution.state == "EXECUTED":
                return execution
            if attempt < 2:
                await asyncio.sleep(self.poll_seconds)
        raise CheckFailed("execution_unresolved")

    async def execute(self, session: Any, intent: OrderIntent) -> ExecutionResult:
        if await self.approve(intent.model_copy(deep=True)) is not True:
            raise CheckFailed("approval_declined")
        # A human may spend longer than the TTL at the confirmation prompt.
        if intent.expires_at <= time.time():
            raise CheckFailed("expired_preparation")
        await self.quote(session)
        if intent.operation == "liquidation":
            await self.verify_position(session, present=True)
        else:
            snapshot = await self.snapshot(session)
            if any(same_contract(item, self.contract) for item in (
                snapshot.positions + snapshot.orders["workingOrders"]
            )):
                raise CheckFailed("target_account_not_flat")
        if intent.expires_at <= time.time():
            raise CheckFailed("expired_preparation")
        self.report["position"] = "UNKNOWN"
        name = (
            "execute_market_order" if intent.operation == "market_order" else "execute_liquidation"
        )
        try:
            execution = self.validate_execution(await self.call(session, name, {
                "intent_id": intent.intent_id, "confirmation_token": intent.confirmation_token,
                "approved": True,
            }), intent)
        except AccountContextChanged:
            raise
        except CheckFailed:
            # An error is not proof that no write occurred. Inspect the same intent only.
            return await self.status(session, intent)
        if execution.state == "REJECTED":
            raise CheckFailed("execution_rejected")
        if execution.state != "EXECUTED":
            return await self.status(session, intent, execution)
        return execution

    async def verify_position(self, session: Any, *, present: bool) -> None:
        for attempt in range(3):
            snapshot = await self.snapshot(session)
            refs = {reference(item) for item in snapshot.positions}
            if not self.baseline_positions <= refs or {
                reference(item) for item in snapshot.orders["workingOrders"]
            } != self.baseline_orders:
                raise CheckFailed("unrelated_account_state_changed")
            found = [item for item in snapshot.positions if reference(item) == self.owned_ref]
            self.report["position"] = "PRESENT" if found else "ABSENT"
            if present and found:
                item = found[0]
                sides = [item[key] for key in ("buySell", "buyOrSell") if key in item]
                quantity = item.get("amount")
                if (
                    not same_contract(item, self.contract) or isinstance(quantity, bool)
                    or not isinstance(quantity, (int, float)) or quantity != self.amount
                    or not sides or any(side is not True for side in sides)
                ):
                    raise CheckFailed("owned_position_mismatch")
                return
            if not present and not found:
                if any(same_contract(item, self.contract) for item in snapshot.positions):
                    raise CheckFailed("unexpected_target_position")
                return
            if attempt < 2:
                await asyncio.sleep(self.poll_seconds)
        raise CheckFailed("position_not_confirmed")

    async def observe(self, session: Any, error: BaseException) -> None:
        if isinstance(error, AccountContextChanged):
            self.report["position"] = "UNKNOWN"
            return
        try:
            snapshot = await self.snapshot(session)
            found = any(
                reference(item) == self.owned_ref if self.owned_ref
                else same_contract(item, self.contract) for item in snapshot.positions
            )
            self.report["position"] = "PRESENT" if found else "ABSENT"
        except CheckFailed:
            self.report["position"] = "UNKNOWN"

    async def run(self) -> dict[str, Any]:
        try:
            if not self.contract.strip() or not math.isfinite(self.amount) or self.amount <= 0:
                raise CheckFailed("invalid_request")
            async with self.connect() as session:
                try:
                    snapshot = await self.snapshot(session)
                    self.baseline_positions = {reference(item) for item in snapshot.positions}
                    self.baseline_orders = {
                        reference(item) for item in snapshot.orders["workingOrders"]
                    }
                    if any(same_contract(item, self.contract) for item in (
                        snapshot.positions + snapshot.orders["workingOrders"]
                    )):
                        raise CheckFailed("target_account_not_flat")
                    settings = tool_payload(await self.call(session, "get_contract_settings", {}))
                    if not isinstance(settings, list) or not any(
                        isinstance(item, dict) and same_contract(item, self.contract)
                        for item in settings
                    ):
                        raise CheckFailed("contract_not_available")
                    await self.quote(session)
                    self.passed()
                    self.stage = "entry"
                    intent = validate_preparation(await self.call(session, "prepare_market_order", {
                        "contract": self.contract, "amount": self.amount, "side": "BUY",
                        "ttl_seconds": 300,
                    }), operation="market_order", contract=self.contract, amount=self.amount)
                    execution = await self.execute(session, intent)
                    if not execution.reference or execution.reference in self.baseline_positions:
                        raise CheckFailed("missing_owned_reference")
                    self.owned_ref = execution.reference
                    await self.verify_position(session, present=True)
                    self.passed()
                except (Exception, asyncio.CancelledError) as error:
                    await self.observe(session, error)
                    raise
            self.stage = "journal_restart"
            self.report["position"] = "UNKNOWN"
            async with self.connect() as session:
                try:
                    await self.status(session, intent, execution)
                    await self.verify_position(session, present=True)
                    self.passed()
                    self.stage = "cleanup"
                    cleanup = validate_preparation(await self.call(session, "prepare_liquidation", {
                        "order_ref": self.owned_ref, "amount": self.amount, "ttl_seconds": 300,
                    }), operation="liquidation", contract=self.contract, amount=self.amount,
                        order_ref=self.owned_ref, binding=intent.account_binding.model_dump())
                    await self.execute(session, cleanup)
                    # A liqRef is optional; independent absence confirms closure.
                    await self.verify_position(session, present=False)
                    self.passed()
                except (Exception, asyncio.CancelledError) as error:
                    await self.observe(session, error)
                    raise
            self.report.update(status="PASS", reason="round_trip_verified", next_action="NONE")
        except (Exception, asyncio.CancelledError) as error:
            if isinstance(error, CheckFailed):
                reason = str(error)
            else:
                reason = "runner_interrupted" if isinstance(error, asyncio.CancelledError) \
                    else "unexpected_runner_error"
            self.report.update(status="FAIL", reason=reason, next_action="REVIEW_RETAINED_JOURNAL")
            if isinstance(error, ToolTransportFailed):
                self.report["transport_diagnostic"] = {
                    "stage": self.stage, "tool": error.tool, "exception_type": error.error_type,
                }
            self.report["checks"].append({"check": self.stage, "status": "FAIL", "reason": reason})
        return self.report


async def run_round_trip(
    connect: Callable, approve: Callable, *, contract: str, amount: float,
    approval_channel: str, poll_seconds: float = 2,
) -> dict[str, Any]:
    return await RoundTrip(
        connect, approve, contract=contract, amount=amount,
        approval_channel=approval_channel, poll_seconds=poll_seconds,
    ).run()


async def console_approval(intent: OrderIntent) -> bool:
    from trader_api_mcp.human_approval import approval_message

    print(approval_message(intent), flush=True)
    print("Approve this exact demo intent? Type CONFIRM: ", end="", flush=True)
    # Isolate blocking console input so cancellation can stop the reader on Windows too.
    reader = await asyncio.create_subprocess_exec(
        sys.executable, "-c",
        "import os, sys\n"
        "line = bytearray()\n"
        "while len(line) < 4096:\n"
        "    char = os.read(sys.stdin.fileno(), 1)\n"
        "    if not char:\n"
        "        break\n"
        "    line.extend(char)\n"
        "    if char == b'\\n':\n"
        "        break\n"
        "sys.stdout.buffer.write(line)\n",
        stdin=sys.stdin, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
    )
    try:
        response, _ = await reader.communicate()
    finally:
        if reader.returncode is None:
            reader.kill()
            await reader.wait()
    return reader.returncode == 0 and response.strip() == b"CONFIRM"


async def run_cli(args: argparse.Namespace) -> dict[str, Any]:
    validate_report_destination(args.output, args.env_file if args.demo else None)
    directory = args.output.expanduser().resolve().parent / f"acceptance-{time.time_ns()}"
    directory.mkdir(parents=True)
    if not args.demo:
        from scripts.acceptance_fixtures import EXPECTED, FixtureSessions

        results = {}
        for scenario, (reason, writes, position) in EXPECTED.items():
            factory = FixtureSessions(directory / scenario / "journal.json", scenario)

            async def simulation_approval(intent: OrderIntent) -> bool:
                return True

            results[scenario] = await run_round_trip(
                factory.connect, simulation_approval, contract="USDJPY", amount=1000,
                approval_channel="FIXTURE", poll_seconds=0,
            )
            report = results[scenario]
            report["matched_expectation"] = (
                report["reason"] == reason and report["position"] == position
                and sum(name.startswith("execute_") for name, _ in factory.calls) == writes
                and report["native_host_approval"] == "UNVERIFIED"
                and report["status"] == ("PASS" if reason == "round_trip_verified" else "FAIL")
            )
        ok = all(report["matched_expectation"] for report in results.values())
        report = {
            "status": "PASS" if ok else "FAIL", "mode": "FIXTURE", "scenarios": results,
            "artifacts_directory": directory.name, "native_host_approval": "UNVERIFIED",
            "ai_tool_selection": "UNVERIFIED",
            "report_type": REPORT_TYPE,
        }
        (directory / "report.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
        return report

    from mcp import ClientSession
    from mcp.client.stdio import StdioServerParameters, stdio_client

    from trader_api_mcp.client_consent import ReviewedIntentConsent
    from trader_api_mcp.config import Settings

    settings = Settings.from_env(env_file=args.env_file)
    if not args.execute or os.getenv("MCP_QA_CONFIRMED_DEMO", "").lower() != "true" \
            or not settings.enable_trading \
            or not settings.require_confirmation:
        raise CheckFailed("demo_trading_and_confirmation_required")
    environment = os.environ.copy()
    environment["PYTHONPATH"] = str(Path(__file__).resolve().parents[1] / "src")
    server = StdioServerParameters(
        command=sys.executable, cwd=Path(__file__).resolve().parents[1], env=environment,
        args=["-m", "trader_api_mcp.server", "--env-file", str(args.env_file.resolve()),
              "--journal-path", str(directory / "journal.json")],
    )

    consent = ReviewedIntentConsent()

    async def approve(intent: OrderIntent) -> bool:
        if await console_approval(intent) is not True:
            return False
        consent.record(intent)
        return True

    @asynccontextmanager
    async def connect():
        async with stdio_client(server) as (read, write), ClientSession(
            read, write, elicitation_callback=consent,
        ) as session:
            async with asyncio.timeout(45):
                await session.initialize()
            try:
                yield session
            finally:
                consent.clear()

    print(f"QA artifacts: {directory}", flush=True)
    report = await run_round_trip(
        connect, approve, contract=args.contract, amount=args.amount,
        approval_channel="CONSOLE",
    )
    report["artifacts_directory"] = directory.name
    report["report_type"] = REPORT_TYPE
    (directory / "report.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
    return report


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=Path("runtime/acceptance-report.json"))
    parser.add_argument("--demo", action="store_true")
    parser.add_argument("--execute", action="store_true")
    parser.add_argument("--env-file", type=Path)
    parser.add_argument("--contract")
    parser.add_argument("--amount", type=float)
    args = parser.parse_args()
    if args.demo and (not args.execute or not args.env_file or not args.contract
                      or args.amount is None):
        parser.error("Demo requires --execute --env-file --contract --amount")
    try:
        validate_report_destination(args.output, args.env_file if args.demo else None)
    except (CheckFailed, OSError, ValueError):
        parser.exit(2, "Report destination is protected or is not an acceptance report.\n")
    try:
        report = asyncio.run(run_cli(args))
    except (Exception, KeyboardInterrupt):
        report = {"status": "FAIL", "reason": "runner_setup_or_interruption",
                  "position": "UNKNOWN", "next_action": "REVIEW_RETAINED_JOURNAL"}
    report["report_type"] = REPORT_TYPE
    try:
        validate_report_destination(args.output, args.env_file if args.demo else None)
    except (CheckFailed, OSError, ValueError):
        parser.exit(2, "Report destination changed; existing file was retained.\n")
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(report, indent=2), encoding="utf-8")
    print(f"Acceptance: {report['status']} | report: {args.output}")
    if "scenarios" in report:
        for name, outcome in report["scenarios"].items():
            match = "expected" if outcome["matched_expectation"] else "unexpected"
            print(f"  {name}: {outcome['status']} ({match}); position={outcome['position']}")
    else:
        print(f"  reason={report['reason']}; position={report['position']}; "
              f"next_action={report['next_action']}")
    print("Native host approval / AI tool selection: UNVERIFIED")
    return 0 if report["status"] == "PASS" else 1


if __name__ == "__main__":
    # Direct script invocation and pytest use the same module import paths.
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    raise SystemExit(main())
