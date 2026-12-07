import json
from contextlib import asynccontextmanager
from types import SimpleNamespace

import pytest

from scripts import manual_pending_order_lifecycle as qa
from trader_api_mcp.config import Settings


@pytest.mark.parametrize("edit_fails", [False, True])
async def test_demo_lifecycle_cleans_all_owned_orders_and_preserves_others(
    monkeypatch, tmp_path, edit_fails,
):
    session, args = fake_run(monkeypatch, tmp_path, edit_fails=edit_fails)
    status = await qa.run(args)
    assert status == int(edit_fails)
    assert session.cancelled == {"1", "2", "3", "4"}
    assert set(session.working) == {"777"}
    assert session.submissions == 4
    assert session.cancel_writes == 4
    assert args.env_file.read_text() == "test config stays unchanged"
    assert list((tmp_path / "runtime").glob("pending-qa-*/report.json"))


async def test_unknown_submission_stops_without_guessing_ownership(monkeypatch, tmp_path):
    session, args = fake_run(monkeypatch, tmp_path, unknown_submission=True)
    assert await qa.run(args) == 1
    assert session.submissions == 1
    assert session.cancel_writes == 0
    assert set(session.working) == {"777", "1"}


async def test_unknown_cancel_is_checked_without_submitting_another_cancel(monkeypatch, tmp_path):
    session, args = fake_run(monkeypatch, tmp_path, unknown_cancel=True)
    assert await qa.run(args) == 1
    assert session.submissions == 1
    assert session.cancel_writes == 1
    assert set(session.working) == {"777", "1"}


@pytest.mark.parametrize("mode", ["new-reference", "error-after-write", "unknown-then-confirmed"])
async def test_duplicate_failure_stops_and_cleans_both_confirmed_orders(
    monkeypatch, tmp_path, mode,
):
    session, args = fake_run(monkeypatch, tmp_path, duplicate_mode=mode)
    assert await qa.run(args) == 1
    assert session.submissions == session.cancel_writes == 2
    assert set(session.working) == {"777"}
    assert not any(item["operation"] == "prepare_edit_order" for item in session.intents.values())
    final = read_report(tmp_path)[-1]
    assert final["unresolved_test_orders"] == final["unresolved_submission_intents"] == []


@pytest.mark.parametrize("mode", [
    "unknown-after-write", "error-missing-status", "baseline-reference",
])
async def test_unknown_duplicate_keeps_intent_and_never_guesses_new_ownership(
    monkeypatch, tmp_path, mode,
):
    session, args = fake_run(monkeypatch, tmp_path, duplicate_mode=mode)
    assert await qa.run(args) == 1
    assert session.submissions == 2
    assert session.cancel_writes == 1
    assert set(session.working) == {"777", "2"}
    final = read_report(tmp_path)[-1]
    assert final["unresolved_submission_intents"] == ["1"]
    assert final["new_working_orders"] == ["2"]


async def test_unknown_duplicate_cannot_be_cleared_by_old_cached_execution(monkeypatch, tmp_path):
    session, args = fake_run(monkeypatch, tmp_path, duplicate_mode="unknown-cached-reference")
    assert await qa.run(args) == 1
    assert session.submissions == session.cancel_writes == 1
    assert set(session.working) == {"777"}
    assert read_report(tmp_path)[-1]["unresolved_submission_intents"] == ["1"]


async def test_existing_contract_order_blocks_before_any_mutation(monkeypatch, tmp_path):
    session, args = fake_run(monkeypatch, tmp_path, existing_contract=True)
    with pytest.raises(RuntimeError, match="existing position or working order"):
        await qa.run(args)
    assert session.submissions == session.cancel_writes == 0


async def test_focused_case_only_submits_one_order(monkeypatch, tmp_path):
    session, args = fake_run(monkeypatch, tmp_path)
    args.case = "SELL-STOP"
    assert await qa.run(args) == 0
    assert session.submissions == session.cancel_writes == 1
    assert session.intents["1"]["side"] == "SELL"
    assert session.intents["1"]["order_type"] == "STOP"


async def test_wrong_readback_order_type_fails_qa_but_still_cleans_up(monkeypatch, tmp_path):
    session, args = fake_run(monkeypatch, tmp_path, inverted_order_type=True)
    args.case = "BUY-LIMIT"
    assert await qa.run(args) == 1
    assert session.submissions == session.cancel_writes == 1
    assert set(session.working) == {"777"}


@pytest.mark.parametrize("guard", ["missing-approval", "wrong-confirmation-token",
                                   "expired-approval"])
async def test_unexpected_guard_execution_is_failed_and_cleaned(monkeypatch, tmp_path, guard):
    session, args = fake_run(monkeypatch, tmp_path, bypass_guard=guard)
    args.case = "BUY-LIMIT"
    assert await qa.run(args) == 1
    assert session.submissions == session.cancel_writes
    assert set(session.working) == {"777"}
    report = read_report(tmp_path)
    assert next(item for item in report if item["check"] == guard)["passed"] is False
    assert report[-1]["unresolved_test_orders"] == []


async def test_guard_execution_with_error_response_is_reconciled_and_cleaned(monkeypatch, tmp_path):
    session, args = fake_run(monkeypatch, tmp_path, bypass_guard="missing-approval",
                             error_after_guard_write=True)
    assert await qa.run(args) == 1
    assert session.submissions == session.cancel_writes == 1
    assert set(session.working) == {"777"}


async def test_expected_error_after_guard_write_cannot_pass_approval_check(monkeypatch, tmp_path):
    session, args = fake_run(monkeypatch, tmp_path, bypass_guard="missing-approval",
                             expected_error_after_guard_write=True)
    assert await qa.run(args) == 1
    assert session.submissions == session.cancel_writes == 1
    assert set(session.working) == {"777"}
    check = next(item for item in read_report(tmp_path) if item["check"] == "missing-approval")
    assert check["passed"] is False


async def test_approved_write_with_error_response_is_reconciled_without_resubmission(
    monkeypatch, tmp_path,
):
    session, args = fake_run(monkeypatch, tmp_path, error_after_approved_write=True)
    assert await qa.run(args) == 1
    assert session.submissions == session.cancel_writes == 1
    assert set(session.working) == {"777"}


@pytest.mark.parametrize("corruption", [
    "baseline_reference", "mismatched_intent", "wrong_operation",
])
async def test_conflicting_execution_result_never_claims_or_cancels_another_order(
    monkeypatch, tmp_path, corruption,
):
    session, args = fake_run(monkeypatch, tmp_path, **{corruption: True})
    assert await qa.run(args) == 1
    assert session.submissions == 1
    assert session.cancel_writes == 0
    assert set(session.working) == {"777", "1"}
    final = read_report(tmp_path)[-1]
    assert final["unresolved_submission_intents"] == ["1"]
    assert final["unresolved_test_orders"] == []


async def test_unavailable_guard_journal_retains_intent_but_cleans_confirmed_reference(
    monkeypatch, tmp_path,
):
    session, args = fake_run(monkeypatch, tmp_path, bypass_guard="missing-approval",
                             unavailable_execution_status=True)
    assert await qa.run(args) == 1
    assert session.submissions == session.cancel_writes == 1
    assert set(session.working) == {"777"}


async def test_missing_journal_after_write_error_retains_unresolved_intent(monkeypatch, tmp_path):
    session, args = fake_run(monkeypatch, tmp_path, error_after_approved_write=True,
                             missing_execution_status=True)
    assert await qa.run(args) == 1
    assert session.submissions == 1
    assert session.cancel_writes == 0
    assert read_report(tmp_path)[-1]["unresolved_submission_intents"] == ["1"]


async def test_unknown_guard_execution_remains_unresolved_without_guessing(monkeypatch, tmp_path):
    session, args = fake_run(monkeypatch, tmp_path, bypass_guard="missing-approval",
                             unknown_submission=True)
    assert await qa.run(args) == 1
    assert session.submissions == 1
    assert session.cancel_writes == 0
    assert read_report(tmp_path)[-1]["unresolved_submission_intents"]


async def test_conflicting_cancelled_and_working_records_do_not_clear_ownership(
    monkeypatch, tmp_path,
):
    session, args = fake_run(monkeypatch, tmp_path, conflicting_buckets=True)
    assert await qa.run(args) == 1
    assert session.submissions == 1
    assert session.cancel_writes == 0
    assert read_report(tmp_path)[-1]["unresolved_test_orders"] == ["1"]


async def test_unrelated_api_error_cannot_pass_invalid_price_check(monkeypatch, tmp_path):
    session, args = fake_run(monkeypatch, tmp_path, unrelated_price_error=True)
    assert await qa.run(args) == 1
    assert session.submissions == session.cancel_writes == 0
    check = next(item for item in read_report(tmp_path) if item["check"] == "invalid-price")
    assert check["passed"] is False
    assert "503" in check["error"]


def read_report(tmp_path):
    return json.loads(next((tmp_path / "runtime").glob("pending-qa-*/report.json")).read_text())


@pytest.mark.parametrize("overrides", [
    {"execute": False}, {"amount": float("nan")}, {"amount": -1},
    {"demo_confirmed": False}, {"require_confirmation": False}, {"enable_trading": False},
])
async def test_unsafe_execution_configuration_never_starts_server(
    monkeypatch, tmp_path, overrides,
):
    session, args = fake_run(monkeypatch, tmp_path, **overrides)
    with pytest.raises(RuntimeError):
        await qa.run(args)
    assert not session.initialized


@pytest.mark.parametrize("payload", [
    {}, {"workingOrders": None}, {"workingOrders": [{"ref": ""}]},
    {"workingOrders": [{"ref": True}]}, {"workingOrders": [{"ref": 0}]},
])
def test_incomplete_snapshot_cannot_be_used_for_order_ownership(payload):
    with pytest.raises(RuntimeError):
        qa.order_refs(payload)


def fake_run(monkeypatch, tmp_path, **options):
    monkeypatch.setattr(qa, "ROOT", tmp_path)
    monkeypatch.setenv(
        "MCP_QA_CONFIRMED_DEMO", "true" if options.get("demo_confirmed", True) else "false",
    )
    monkeypatch.setattr(Settings, "from_env", lambda **_: SimpleNamespace(
        environment=options.get("environment", "demo"),
        enable_trading=options.get("enable_trading", True),
        require_confirmation=options.get("require_confirmation", True),
    ))
    selected_file = tmp_path / ".env"
    selected_file.write_text("test config stays unchanged")
    args = SimpleNamespace(env_file=selected_file, execute=options.get("execute", True),
                           amount=options.get("amount", 10), contract="TESTFX", case=None)
    session = FakeSession(options)

    @asynccontextmanager
    async def stdio(_server):
        yield None, None

    @asynccontextmanager
    async def client_session(_read, _write):
        yield session

    async def no_wait(_seconds):
        pass

    monkeypatch.setattr(qa, "stdio_client", stdio)
    monkeypatch.setattr(qa, "ClientSession", client_session)
    monkeypatch.setattr(qa.asyncio, "sleep", no_wait)
    return session, args


class FakeSession:
    def __init__(self, options):
        self.options = options
        contract = "TESTFX" if options.get("existing_contract") else "OTHER"
        self.working = {"777": {"ref": "777", "contract": contract}}
        self.cancelled = set()
        self.finished = {}
        self.submissions = 0
        self.cancel_writes = 0
        self.intents = {}
        self.results = {}
        self.initialized = False

    async def initialize(self):
        self.initialized = True

    async def call_tool(self, name, args):
        def result(payload=None, error=False, message="QA simulated error"):
            return SimpleNamespace(isError=error, structuredContent=payload,
                                   content=[SimpleNamespace(text=message)])

        if name == "get_working_orders":
            return result({"workingOrders": list(self.working.values()), "executedOrders": [],
                           "cancelledOrders": [{"ref": ref} for ref in self.cancelled]})
        if name == "get_open_positions":
            return result({"result": []})
        if name == "get_contract_settings":
            return result({"result": [{"market": "TESTFX", "decimalPlace": 2}]})
        if name == "get_latest_quote":
            return result({"bid": 100, "ask": 101})
        if name.startswith("prepare_"):
            if args.get("price") == 0:
                return result(error=True, message=(
                    "getContractSetting returned HTTP 503"
                    if self.options.get("unrelated_price_error")
                    else "price must be a finite number greater than zero."
                ))
            intent_id = str(len(self.intents) + 1)
            intent = {"intent_id": intent_id, "confirmation_token": "qa-token",
                      "expires_at": 0, "details": dict(args), "contract": "TESTFX",
                      "amount": 10, "operation": "pending_order"}
            if name == "prepare_pending_order":
                intent["details"] = {
                    "contractCode": args["contract"], "amount": args["amount"],
                    "buyOrSell": args["side"] == "BUY", "price": args["price"],
                    "limitOrStop": args["order_type"] == "LIMIT",
                    "goodTill": args.get("good_till", 1), "close": False,
                }
                if "take_profit_price" in args:
                    intent["details"].update({"takeProfitPrice": args["take_profit_price"],
                                              "takeProfitGoodTill": args["good_till"],
                                              "stopLossPrice": args["stop_loss_price"],
                                              "stopLossGoodTill": args["good_till"]})
            self.intents[intent_id] = dict(intent, operation=name, **args)
            return result(intent)
        if name == "get_order_detail":
            record = self.working.get(args["order_ref"], self.finished.get(args["order_ref"]))
            detail = dict(record)
            if self.options.get("inverted_order_type"):
                detail["limitOrStop"] = not detail["limitOrStop"]
            return result({"result": detail})
        if name == "get_execution_status":
            if self.options.get("unavailable_execution_status"):
                return result(error=True, message="Execution status returned HTTP 503")
            if self.options.get("missing_execution_status"):
                return result({"result": None})
            return result({"result": self.results.get(args["intent_id"])})
        if name.startswith("execute_"):
            intent = self.intents[args["intent_id"]]
            guard = None
            if not args["approved"]:
                guard, message = "missing-approval", (
                    "Explicit user approval is required before execution."
                )
            elif args["confirmation_token"] != "qa-token":
                guard, message = "wrong-confirmation-token", (
                    "The confirmation token does not match the prepared operation."
                )
            elif intent.get("ttl_seconds") == 30:
                guard, message = "expired-approval", (
                    "pending_order intent has expired; prepare a new operation."
                )
            if guard and self.options.get("bypass_guard") != guard:
                return result(error=True, message=message)
            duplicate_mode = (
                self.options.get("duplicate_mode") if name == "execute_pending_order"
                and args["intent_id"] in self.results else None
            )
            if duplicate_mode == "unknown-cached-reference":
                return result(dict(self.results[args["intent_id"]], state="UNKNOWN"))
            if duplicate_mode:
                self.results.pop(args["intent_id"])
            if args["intent_id"] in self.results:
                return result(self.results[args["intent_id"]])
            state, reference = "EXECUTED", intent.get("order_ref")
            if name == "execute_pending_order":
                self.submissions += 1
                reference = str(self.submissions)
                self.working[reference] = {"ref": reference, "contract": "TESTFX",
                                           "requestPrice": intent["price"],
                                           "amount": 10, "buyOrSell": intent["side"] == "BUY",
                                           "limitOrStop": intent["order_type"] == "STOP",
                                           "good": intent.get("good_till", 1)}
                if "take_profit_price" in intent:
                    self.working[reference].update({
                        "takeProfitPrice": intent["take_profit_price"],
                        "takeProfitGood": intent["good_till"],
                        "stopLossPrice": intent["stop_loss_price"],
                        "stopLossGood": intent["good_till"],
                    })
                if self.options.get("conflicting_buckets"):
                    self.cancelled.add(reference)
                if self.options.get("unknown_submission"):
                    state, reference = "UNKNOWN", None
            elif name == "execute_edit_order":
                if self.options.get("edit_fails"):
                    state = "UNKNOWN"
                else:
                    self.working[reference]["requestPrice"] = intent["price"]
            elif name == "execute_cancel_order":
                self.cancel_writes += 1
                if self.options.get("unknown_cancel"):
                    state = "UNKNOWN"
                else:
                    self.finished[reference] = self.working[reference]
                    del self.working[reference]
                    self.cancelled.add(reference)
            execution = {"intent_id": args["intent_id"], "state": state,
                         "operation": "pending_order" if name == "execute_pending_order"
                         else name.removeprefix("execute_"),
                         "reference": reference, "client_order_id": int(args["intent_id"]),
                         "confirmation_evidence": "QA", "details": {}}
            if name == "execute_pending_order":
                if self.options.get("baseline_reference"):
                    execution["reference"] = "777"
                if self.options.get("mismatched_intent"):
                    execution["intent_id"] = "another-intent"
                if self.options.get("wrong_operation"):
                    execution["operation"] = "market_order"
            self.results[args["intent_id"]] = execution
            if duplicate_mode == "unknown-after-write":
                execution.update(state="UNKNOWN", reference=None)
            if duplicate_mode == "unknown-then-confirmed":
                return result(dict(execution, state="UNKNOWN", reference=None))
            if duplicate_mode == "baseline-reference":
                execution["reference"] = "777"
            if duplicate_mode == "error-missing-status":
                self.results.pop(args["intent_id"])
            if duplicate_mode in {"error-after-write", "error-missing-status"}:
                return result(error=True, message="Request returned HTTP 503")
            if guard and self.options.get("expected_error_after_guard_write"):
                return result(error=True, message=message)
            if guard and self.options.get("error_after_guard_write"):
                return result(error=True, message="Request returned HTTP 503")
            if name == "execute_pending_order" and self.options.get("error_after_approved_write"):
                return result(error=True, message="Request returned HTTP 503")
            return result(execution)
        raise AssertionError(f"Unexpected tool: {name}")
