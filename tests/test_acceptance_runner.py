import json
import subprocess
import sys
import time
from contextlib import asynccontextmanager

import pytest
from anyio import EndOfStream
from mcp.types import CallToolResult

from scripts.acceptance_fixtures import FixtureSessions
from scripts.acceptance_runner import CheckFailed, run_round_trip, validate_preparation


def prepared_payload(**updates):
    return {
        "intent_id": "fixture-cleanup", "confirmation_token": "fixture-token",
        "operation": "liquidation", "contract": "", "amount": 1000,
        "order_ref": "42", "expires_at": time.time() + 300,
        "confirmation_required": True,
        "account_binding": {
            "environment": "unverified", "fingerprint": "a" * 64,
            "basis": "LOCAL_CREDENTIAL_CONTEXT",
        },
        "request_hash": "b" * 64, **updates,
    }


@pytest.mark.parametrize("enveloped", [False, True])
def test_reference_targeted_liquidation_accepts_empty_contract_and_false_error(enveloped):
    payload = prepared_payload()
    result = CallToolResult(
        content=[], isError=False,
        structuredContent={"result": payload} if enveloped else payload,
    )
    intent = validate_preparation(
        result, operation="liquidation", contract="USDJPY", amount=1000,
        order_ref="42", binding=payload["account_binding"],
    )
    assert intent.contract == ""
    assert intent.order_ref == "42"
    assert json.loads(intent.model_dump_json())["confirmation_token"] == "fixture-token"


@pytest.mark.parametrize("changes,reason", [
    ({"order_ref": "another-position"}, "prepared_request_mismatch"),
    ({"amount": 10}, "prepared_request_mismatch"),
    ({"expires_at": time.time() - 1}, "expired_preparation"),
    ({"confirmation_required": False}, "invalid_approval_binding"),
    ({"side": "SELL"}, "prepared_request_mismatch"),
])
def test_invalid_cleanup_is_never_approved(changes, reason):
    result = CallToolResult(content=[], structuredContent=prepared_payload(**changes))
    with pytest.raises(CheckFailed, match=reason):
        validate_preparation(
            result, operation="liquidation", contract="USDJPY", amount=1000, order_ref="42",
        )


def test_tool_error_is_not_a_preparation():
    result = CallToolResult(content=[], isError=True, structuredContent=prepared_payload())
    with pytest.raises(CheckFailed, match="tool_error"):
        validate_preparation(
            result, operation="liquidation", contract="USDJPY", amount=1000, order_ref="42",
        )


async def approve_fixture(intent):
    return True


@pytest.mark.asyncio
@pytest.mark.parametrize("exception,expected", [
    (TimeoutError("secret-token"), "TimeoutError"),
    (ConnectionResetError("secret-token"), "ConnectionResetError"),
    (EndOfStream("secret-token"), "EndOfStream"),
    (ExceptionGroup("secret-token", [TimeoutError("secret-token")]), "ExceptionGroup"),
    (RuntimeError("secret-token"), "other_exception"),
])
async def test_prepare_transport_error_is_sanitized_and_never_retried(
    tmp_path, exception, expected,
):
    factory = FixtureSessions(tmp_path / "journal.json")
    original_connect = factory.connect

    @asynccontextmanager
    async def connect():
        async with original_connect() as session:
            original_call = session.call_tool

            async def call(name, arguments):
                result = await original_call(name, arguments)
                if name == "prepare_market_order":
                    raise exception
                return result

            session.call_tool = call
            yield session

    report = await run_round_trip(
        connect, approve_fixture, contract="USDJPY", amount=1000,
        approval_channel="FIXTURE", poll_seconds=0,
    )
    assert report["status"] == "FAIL"
    assert report["reason"] == "tool_transport_error"
    assert report["transport_diagnostic"] == {
        "stage": "entry", "tool": "prepare_market_order", "exception_type": expected,
    }
    assert "secret-token" not in json.dumps(report)
    assert "fixture-confirmation" not in json.dumps(report)
    assert sum(name == "prepare_market_order" for name, _ in factory.calls) == 1
    assert not any(name.startswith("execute_") for name, _ in factory.calls)
    assert "fixture-buy" in json.loads(factory.journal.read_text())["intents"]


@pytest.mark.asyncio
@pytest.mark.parametrize("scenario", ["success", "missing_cleanup_reference"])
async def test_round_trip_restarts_session_and_only_closes_its_own_position(tmp_path, scenario):
    factory = FixtureSessions(tmp_path / "journal.json", scenario)
    report = await run_round_trip(
        factory.connect, approve_fixture, contract="USDJPY", amount=1000,
        approval_channel="FIXTURE", poll_seconds=0,
    )
    assert report["status"] == "PASS"
    assert report["position"] == "ABSENT"
    assert factory.connections == 2
    writes = [(name, args) for name, args in factory.calls if name.startswith("execute_")]
    assert [name for name, _ in writes] == ["execute_market_order", "execute_liquidation"]
    assert writes[0][1]["intent_id"] == "fixture-buy"
    assert writes[1][1]["intent_id"] == "fixture-cleanup"
    assert report["native_host_approval"] == "UNVERIFIED"
    assert report["ai_tool_selection"] == "UNVERIFIED"
    assert "fixture-confirmation" not in json.dumps(report)
    assert "fixture-position" not in json.dumps(report)


@pytest.mark.asyncio
@pytest.mark.parametrize("scenario,reason,writes", [
    ("rejected", "execution_rejected", 1),
    ("unknown", "execution_unresolved", 1),
    ("cleanup_unknown", "execution_unresolved", 2),
    ("expired", "expired_preparation", 0),
    ("restart_missing", "missing_execution_status", 1),
    ("tool_error", "missing_execution_status", 1),
    ("stale_quote", "quote_not_fresh", 0),
])
async def test_failures_never_resubmit_or_cleanup_without_confirmed_ownership(
    tmp_path, scenario, reason, writes,
):
    factory = FixtureSessions(tmp_path / "journal.json", scenario)
    report = await run_round_trip(
        factory.connect, approve_fixture, contract="USDJPY", amount=1000,
        approval_channel="FIXTURE", poll_seconds=0,
    )
    assert report["status"] == "FAIL"
    assert report["reason"] == reason
    assert sum(name.startswith("execute_") for name, _ in factory.calls) == writes
    if scenario in {"cleanup_unknown", "restart_missing"}:
        assert report["position"] == "PRESENT"


@pytest.mark.asyncio
@pytest.mark.parametrize("cleanup", [False, True])
async def test_decline_does_not_submit(tmp_path, cleanup):
    factory = FixtureSessions(tmp_path / "journal.json")

    async def decline(intent):
        return (intent.operation == "liquidation") != cleanup

    report = await run_round_trip(
        factory.connect, decline, contract="USDJPY", amount=1000,
        approval_channel="FIXTURE", poll_seconds=0,
    )
    assert report["reason"] == "approval_declined"
    assert sum(name.startswith("execute_") for name, _ in factory.calls) == int(cleanup)
    retained = json.loads(factory.journal.read_text())["intents"]
    name = "fixture-cleanup" if cleanup else "fixture-buy"
    assert retained[name]["confirmation_token"] == "fixture-confirmation"


@pytest.mark.asyncio
async def test_expiry_after_human_wait_is_checked_again(tmp_path, monkeypatch):
    factory = FixtureSessions(tmp_path / "journal.json")

    async def approve_after_expiry(intent):
        monkeypatch.setattr("scripts.acceptance_runner.time.time", lambda: intent.expires_at + 1)
        return True

    report = await run_round_trip(
        factory.connect, approve_after_expiry, contract="USDJPY", amount=1000,
        approval_channel="FIXTURE", poll_seconds=0,
    )
    assert report["reason"] == "expired_preparation"
    assert not any(name.startswith("execute_") for name, _ in factory.calls)


@pytest.mark.asyncio
async def test_manual_close_during_cleanup_approval_does_not_liquidate_again(tmp_path):
    factory = FixtureSessions(tmp_path / "journal.json")
    original_connect = factory.connect

    @asynccontextmanager
    async def connect():
        async with original_connect() as session:
            async def approval(intent):
                if intent.operation == "liquidation":
                    session.state["positions"] = []
                    session.save()
                return True

            connect.approve = approval
            yield session

    async def approve(intent):
        return await connect.approve(intent)

    report = await run_round_trip(
        connect, approve, contract="USDJPY", amount=1000,
        approval_channel="FIXTURE", poll_seconds=0,
    )
    assert report["status"] == "FAIL"
    assert report["position"] == "ABSENT"
    assert not any(name == "execute_liquidation" for name, _ in factory.calls)


@pytest.mark.asyncio
async def test_preexisting_position_blocks_entry_and_cleanup(tmp_path):
    journal = tmp_path / "journal.json"
    journal.write_text(json.dumps({"positions": [{
        "ref": "someone-elses-position", "contractCode": "USDJPY", "amount": 1000,
        "buyOrSell": True,
    }], "executions": {}}))
    factory = FixtureSessions(journal)
    report = await run_round_trip(
        factory.connect, approve_fixture, contract="USDJPY", amount=1000,
        approval_channel="FIXTURE", poll_seconds=0,
    )
    assert report["reason"] == "target_account_not_flat"
    assert report["position"] == "PRESENT"
    assert not any(name.startswith(("prepare_", "execute_")) for name, _ in factory.calls)


@pytest.mark.asyncio
async def test_unrelated_positions_are_preserved(tmp_path):
    journal = tmp_path / "journal.json"
    other = {"ref": "keep-this-position", "contractCode": "EUR", "amount": 2000,
             "buyOrSell": True}
    journal.write_text(json.dumps({"positions": [other], "executions": {}}))
    factory = FixtureSessions(journal)
    report = await run_round_trip(
        factory.connect, approve_fixture, contract="USDJPY", amount=1000,
        approval_channel="FIXTURE", poll_seconds=0,
    )
    assert report["status"] == "PASS"
    assert json.loads(journal.read_text())["positions"] == [other]
    cleanup = [args for name, args in factory.calls if name == "prepare_liquidation"]
    assert cleanup == [{"order_ref": "fixture-position", "amount": 1000, "ttl_seconds": 300}]


@pytest.mark.asyncio
@pytest.mark.parametrize("fault,reason", [
    ("different_cleanup_account", "account_binding_mismatch"),
    ("changed_client_id", "client_order_id_changed"),
    ("wrong_reference", "execution_changed_after_restart"),
    ("missing_snapshot", "invalid_account_snapshot"),
    ("unavailable_final_snapshot", "tool_error"),
])
async def test_bad_readback_never_becomes_a_success(tmp_path, fault, reason):
    factory = FixtureSessions(tmp_path / "journal.json")

    @asynccontextmanager
    async def connect():
        async with factory.connect() as session:
            original = session.call_tool

            async def call(name, args):
                result = await original(name, args)
                data = result.structuredContent["result"]
                if fault == "different_cleanup_account" and name == "prepare_liquidation":
                    data["account_binding"] = dict(data["account_binding"], fingerprint="c" * 64)
                if fault == "changed_client_id" and name == "get_execution_status":
                    data["client_order_id"] = 999
                if fault == "wrong_reference" and name == "get_execution_status":
                    data["reference"] = "other-position"
                if fault == "missing_snapshot" and name == "get_account_snapshot":
                    result.structuredContent = {"result": {"balance": {}}}
                if fault == "unavailable_final_snapshot" and name == "get_account_snapshot" \
                        and "fixture-cleanup" in session.state["executions"]:
                    return CallToolResult(content=[], isError=True)
                return result

            session.call_tool = call
            yield session

    report = await run_round_trip(
        connect, approve_fixture, contract="USDJPY", amount=1000,
        approval_channel="FIXTURE", poll_seconds=0,
    )
    assert report["status"] == "FAIL"
    assert report["reason"] == reason
    if fault in {"missing_snapshot", "unavailable_final_snapshot"}:
        assert report["position"] == "UNKNOWN"
    if fault != "unavailable_final_snapshot":
        assert not any(name == "execute_liquidation" for name, _ in factory.calls)


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["market_order", "liquidation"])
async def test_tool_error_after_success_reconciles_without_another_write(tmp_path, operation):
    factory = FixtureSessions(tmp_path / "journal.json", "missing_cleanup_reference")
    target_tool = "execute_" + operation

    @asynccontextmanager
    async def connect():
        async with factory.connect() as session:
            original = session.call_tool

            async def call(name, args):
                result = await original(name, args)
                if name == target_tool:
                    return CallToolResult(content=[], isError=True)
                return result

            session.call_tool = call
            yield session

    report = await run_round_trip(
        connect, approve_fixture, contract="USDJPY", amount=1000,
        approval_channel="FIXTURE", poll_seconds=0,
    )
    assert report["status"] == "PASS"
    assert sum(name == target_tool for name, _ in factory.calls) == 1
    assert report["position"] == "ABSENT"


@pytest.mark.asyncio
async def test_cancelled_approval_retains_position_without_cleanup_write(tmp_path):
    import asyncio

    factory = FixtureSessions(tmp_path / "journal.json")

    async def cancelled(intent):
        if intent.operation == "liquidation":
            raise asyncio.CancelledError
        return True

    report = await run_round_trip(
        factory.connect, cancelled, contract="USDJPY", amount=1000,
        approval_channel="FIXTURE", poll_seconds=0,
    )
    assert report["reason"] == "runner_interrupted"
    assert report["position"] == "PRESENT"
    assert not any(name == "execute_liquidation" for name, _ in factory.calls)
    assert json.loads(factory.journal.read_text())["positions"]


@pytest.mark.asyncio
async def test_documented_snapshot_buy_sell_field_is_supported(tmp_path):
    factory = FixtureSessions(tmp_path / "journal.json")

    @asynccontextmanager
    async def connect():
        async with factory.connect() as session:
            original = session.call_tool

            async def call(name, args):
                result = await original(name, args)
                if name == "get_account_snapshot":
                    for position in result.structuredContent["result"]["positions"]:
                        if "buyOrSell" in position:
                            position["buySell"] = position.pop("buyOrSell")
                return result

            session.call_tool = call
            yield session

    report = await run_round_trip(
        connect, approve_fixture, contract="USDJPY", amount=1000,
        approval_channel="FIXTURE", poll_seconds=0,
    )
    assert report["status"] == "PASS"


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", ["market_order", "liquidation"])
async def test_expiry_during_either_approval_preserves_original_scope(tmp_path, monkeypatch, stage):
    factory = FixtureSessions(tmp_path / "journal.json")

    async def approval(intent):
        if intent.operation == stage:
            monkeypatch.setattr(
                "scripts.acceptance_runner.time.time", lambda: intent.expires_at + 1,
            )
        return True

    report = await run_round_trip(
        factory.connect, approval, contract="USDJPY", amount=1000,
        approval_channel="FIXTURE", poll_seconds=0,
    )
    assert report["reason"] == "expired_preparation"
    writes = sum(name.startswith("execute_") for name, _ in factory.calls)
    assert writes == int(stage == "liquidation")
    if stage == "liquidation":
        assert report["position"] == "PRESENT"


def test_default_cli_is_offline_and_reports_expected_failure_cases(tmp_path, monkeypatch):
    from pathlib import Path

    root = Path(__file__).resolve().parents[1]
    output = tmp_path / "report.json"
    monkeypatch.setenv("TRADER_API_ENVIRONMENT", "live")
    monkeypatch.setenv("TRADER_API_KEY", "never-echo-this-sentinel")
    result = subprocess.run(
        [sys.executable, str(root / "scripts/acceptance_runner.py"), "--output", str(output)],
        cwd=tmp_path, capture_output=True, text=True, timeout=30,
    )
    assert result.returncode == 0, result.stderr
    report = json.loads(output.read_text())
    assert report["mode"] == "FIXTURE"
    assert report["status"] == "PASS"
    assert len(report["scenarios"]) == 9
    assert all(item["matched_expectation"] for item in report["scenarios"].values())
    assert "never-echo-this-sentinel" not in output.read_text() + result.stdout + result.stderr


def test_demo_cli_requires_explicit_scope_before_loading_config(tmp_path):
    from pathlib import Path

    root = Path(__file__).resolve().parents[1]
    result = subprocess.run(
        [sys.executable, str(root / "scripts/acceptance_runner.py"), "--demo"],
        cwd=tmp_path, capture_output=True, text=True, timeout=30,
    )
    assert result.returncode == 2
    assert "Demo requires --execute --env-file --contract --amount" in result.stderr
    assert not (tmp_path / "runtime").exists()


@pytest.mark.parametrize("destination", ["config", "journal"])
def test_report_destination_cannot_replace_config_or_original_journal(tmp_path, destination):
    from pathlib import Path

    root = Path(__file__).resolve().parents[1]
    config = tmp_path / ".env"
    journal = tmp_path / "original-journal.json"
    config.write_text("TRADER_API_ENVIRONMENT=demo\n"
                      "TRADER_MCP_JOURNAL_PATH=original-journal.json\n")
    journal.write_text('{"intents": [], "results": {}}')
    output = config if destination == "config" else journal
    before = output.read_bytes()
    result = subprocess.run(
        [sys.executable, str(root / "scripts/acceptance_runner.py"),
         "--demo", "--execute", "--env-file", str(config), "--contract", "USDJPY",
         "--amount", "1000", "--output", str(output)],
        cwd=tmp_path, capture_output=True, text=True, timeout=30,
    )
    assert result.returncode == 2
    assert output.read_bytes() == before
    assert not list(tmp_path.glob("acceptance-*"))


def test_existing_acceptance_report_can_be_refreshed(tmp_path):
    from pathlib import Path

    root = Path(__file__).resolve().parents[1]
    output = tmp_path / "report.json"
    command = [sys.executable, str(root / "scripts/acceptance_runner.py"),
               "--output", str(output)]
    first = subprocess.run(command, cwd=tmp_path, capture_output=True, text=True, timeout=30)
    first_report = json.loads(output.read_text())
    second = subprocess.run(command, cwd=tmp_path, capture_output=True, text=True, timeout=30)
    second_report = json.loads(output.read_text())
    assert first.returncode == second.returncode == 0
    assert first_report["artifacts_directory"] != second_report["artifacts_directory"]
    assert second_report["status"] == "PASS"
    assert (tmp_path / first_report["artifacts_directory"] / "report.json").exists()


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", ["restart", "cleanup"])
async def test_account_context_change_keeps_original_position_unknown(tmp_path, stage):
    factory = FixtureSessions(tmp_path / "journal.json")
    boundary = "get_execution_status" if stage == "restart" else "prepare_liquidation"

    @asynccontextmanager
    async def connect():
        async with factory.connect() as session:
            original = session.call_tool

            async def call(name, args):
                result = await original(name, args)
                if factory.connections == 2 and name == boundary:
                    data = dict(result.structuredContent["result"])
                    if stage == "restart":
                        data.update(
                            state="UNKNOWN", reference=None, next_safe_action="MANUAL_REVIEW",
                            last_check_error="Account or approval binding could not be verified.",
                        )
                    else:
                        data["account_binding"] = dict(
                            data["account_binding"], fingerprint="c" * 64,
                        )
                    result.structuredContent = {"result": data}
                    # The new account is flat; the old account's position is still open.
                    session.state["positions"] = []
                return result

            session.call_tool = call
            yield session

    report = await run_round_trip(
        connect, approve_fixture, contract="USDJPY", amount=1000,
        approval_channel="FIXTURE", poll_seconds=0,
    )
    assert report["status"] == "FAIL"
    assert report["position"] == "UNKNOWN"
    assert factory.calls[-1][0] == boundary
    assert not any(name == "execute_liquidation" for name, _ in factory.calls)
    assert json.loads(factory.journal.read_text())["positions"]


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["market_order", "liquidation"])
async def test_execution_requiring_manual_review_stops_further_reads(tmp_path, operation):
    factory = FixtureSessions(tmp_path / "journal.json")
    boundary = "execute_" + operation

    @asynccontextmanager
    async def connect():
        async with factory.connect() as session:
            original = session.call_tool

            async def call(name, args):
                result = await original(name, args)
                if name == boundary:
                    data = dict(result.structuredContent["result"])
                    data.update(state="UNKNOWN", reference=None, next_safe_action="MANUAL_REVIEW")
                    result.structuredContent = {"result": data}
                return result

            session.call_tool = call
            yield session

    report = await run_round_trip(
        connect, approve_fixture, contract="USDJPY", amount=1000,
        approval_channel="FIXTURE", poll_seconds=0,
    )
    assert report["status"] == "FAIL"
    assert report["reason"] == "execution_requires_manual_review"
    assert report["position"] == "UNKNOWN"
    assert factory.calls[-1][0] == boundary
    assert sum(name == boundary for name, _ in factory.calls) == 1


def test_cancelled_console_approval_exits_without_enter():
    code = """
import asyncio
import json
from scripts.acceptance_runner import console_approval
from trader_api_mcp.models import OrderIntent

async def main():
    intent = OrderIntent.model_validate(json.loads(PAYLOAD))
    task = asyncio.create_task(console_approval(intent))
    await asyncio.sleep(0.3)
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        print("CANCELLED", flush=True)

asyncio.run(main())
""".replace("PAYLOAD", repr(json.dumps(prepared_payload())))
    process = subprocess.Popen(
        [sys.executable, "-c", code], stdin=subprocess.PIPE,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    )
    try:
        # Keep stdin open and send no newline; communicate() would close it.
        process.wait(timeout=10)
        stdout, stderr = process.communicate()
        assert process.returncode == 0, stderr
        assert "CANCELLED" in stdout
        assert "fixture-token" not in stdout
    finally:
        if process.poll() is None:
            process.kill()
            process.communicate()


@pytest.mark.parametrize("response,approved", [("CONFIRM\n", True), ("no\n", False), ("", False)])
def test_console_approval_requires_exact_confirmation(response, approved):
    code = """
import asyncio
import json
from scripts.acceptance_runner import console_approval
from trader_api_mcp.models import OrderIntent
intent = OrderIntent.model_validate(json.loads(PAYLOAD))
print("APPROVED=" + str(asyncio.run(console_approval(intent))))
""".replace("PAYLOAD", repr(json.dumps(prepared_payload())))
    result = subprocess.run(
        [sys.executable, "-c", code], input=response,
        capture_output=True, text=True, timeout=10,
    )
    assert result.returncode == 0, result.stderr
    assert f"APPROVED={approved}" in result.stdout
    assert "fixture-token" not in result.stdout


def test_separate_console_prompts_do_not_consume_each_others_input():
    code = """
import asyncio
import json
from scripts.acceptance_runner import console_approval
from trader_api_mcp.models import OrderIntent

async def main():
    intent = OrderIntent.model_validate(json.loads(PAYLOAD))
    first = await console_approval(intent)
    second = await console_approval(intent)
    print("APPROVALS=" + str((first, second)))

asyncio.run(main())
""".replace("PAYLOAD", repr(json.dumps(prepared_payload())))
    result = subprocess.run(
        [sys.executable, "-c", code], input="no\nCONFIRM\n",
        capture_output=True, text=True, timeout=10,
    )
    assert result.returncode == 0, result.stderr
    assert "APPROVALS=(False, True)" in result.stdout
