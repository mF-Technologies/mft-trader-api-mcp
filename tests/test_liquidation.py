import asyncio
import json
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from mcp.server.elicitation import AcceptedElicitation, CancelledElicitation, DeclinedElicitation
from mcp.shared.memory import create_connected_server_and_client_session
from mcp.types import ElicitResult

from trader_api_mcp.backend import TraderBackend, _PendingIntent
from trader_api_mcp.config import Settings
from trader_api_mcp.human_approval import HumanApprovalGate, TradeConsent, approval_message
from trader_api_mcp.models import ExecutionResult, ExecutionState, Freshness, OrderIntent, Quote
from trader_api_mcp.server import create_server
from trader_api_mcp.trader_client import ApiError, TraderApiClient

RULES = {"market": "EUR", "contractSize": 1, "minTradeLot": 1, "minLotIncrementUnit": 1}


@dataclass
class Account:
    buy: bool = True
    remaining: float | None = 10
    after_submission: float | None = 6
    status: int = 200
    response: object = field(default_factory=lambda: {"liqRef": "1001"})
    history: bool = True
    order_client_id: int | None = None
    wrong_order_client_id: bool = False
    history_overrides: dict = field(default_factory=dict)
    detail_overrides: dict = field(default_factory=dict)
    reads: list[str] = field(default_factory=list)
    execution_time: str | None = "CURRENT_EXECUTION_TIME"
    read_error: int | None = None
    detail_missing: bool = False
    snapshot_amount: float | None = None
    snapshot_client_ids: dict = field(default_factory=dict)
    submitted: list = field(default_factory=list)

    def position(self):
        if self.remaining is None or self.detail_missing:
            return None
        return {"ref": "42", "contractCode": "EUR", "amount": self.remaining,
                "buyOrSell": self.buy, "clientOrderId": 111}

    def positions(self):
        baseline = {"ref": "99", "contract": "USDJPY", "amount": 1000, "buySell": False}
        target = [] if self.remaining is None else [{
            "ref": "42", "contract": "EUR", "amount": (
                self.snapshot_amount if self.snapshot_amount is not None else self.remaining
            ), "buySell": self.buy, **self.snapshot_client_ids,
        }]
        return {"positions": [*target, baseline]}

    async def request(self, method, url, **kwargs):
        route = url.rsplit("/", 1)[-1]
        if method == "POST":
            assert route == "liquidate"
            self.submitted.append(kwargs["json"])
            self.order_client_id = kwargs["json"]["clientOrderId"]
            self.remaining = self.after_submission
            if self.execution_time == "CURRENT_EXECUTION_TIME":
                self.execution_time = datetime.now(UTC).isoformat()
            if self.status >= 400:
                raise ApiError("fixture submission error", status_code=self.status)
            if self.response is None:
                return httpx.Response(self.status, content=b"")
            return httpx.Response(self.status, json=self.response)
        if self.read_error is not None and self.submitted:
            raise ApiError("fixture read error", status_code=self.read_error)
        self.reads.append(route)
        if route == "positionDetail":
            position = self.position()
            if position is None:
                raise ApiError("fixture absent", status_code=404)
            return httpx.Response(200, json=position)
        if route == "getPositionToday":
            return httpx.Response(200, json=self.positions())
        if route == "getLiquidationToday":
            return httpx.Response(200, json={"liquidations": [
                {"liqRef": 1001, "origRef": 42, "origClientOrderId": 111,
                 "liqClientOrderId": self.order_client_id, **self.history_overrides},
            ] if self.history else []})
        if route == "getLiquidationDetail":
            return httpx.Response(200, json={
                "buyAsNewOrder": not self.buy, "contractCode": "EUR",
                "amount": self.submitted[0]["amount"],
                "buyOrderNo": "42" if self.buy else "900",
                "sellOrderNo": "900" if self.buy else "42",
                "buyClientOrderId" if self.buy else "sellClientOrderId": 111,
                "sellClientOrderId" if self.buy else "buyClientOrderId": (
                    -1 if self.wrong_order_client_id else self.order_client_id
                ),
                "sellExecutedTime" if self.buy else "buyExecutedTime": self.execution_time,
                **self.detail_overrides,
            })
        if route == "getOrderDetail":
            raise ApiError("A closing deal is not an executed pending order.", status_code=404)
        raise AssertionError(f"Unexpected route {route}")


def backend_for(tmp_path, account):
    settings = Settings(
        environment="demo", api_key="fixture-api", username="fixture-user", trade_key="fixture",
        web_proxy_url="https://proxy.invalid", fxserver_rest_url="https://fx.invalid",
        fxserver_ws_url="wss://fx.invalid", price_agent_ws_url="wss://price.invalid",
        chart_server_url="https://chart.invalid", enable_trading=True,
        require_confirmation=True, journal_path=str(tmp_path / "journal.json"),
    )
    backend = TraderBackend(settings)
    backend._client = TraderApiClient(
        web_proxy_url=settings.web_proxy_url, fxserver_url=settings.fxserver_rest_url,
        chart_server_url=settings.chart_server_url, api_key="fixture-api",
    )
    backend._client._auth_headers = AsyncMock(return_value={"Authorization": "Bearer fixture"})
    backend._client._request = AsyncMock(side_effect=account.request)
    backend.contract_settings = AsyncMock(return_value=[dict(RULES)])
    backend.latest_quote = AsyncMock(return_value=Quote(
        contract="EUR", bid=1.1, ask=1.2, price_tag_present=True,
        freshness=Freshness(status="FRESH"),
    ))
    return backend


@pytest.fixture(autouse=True)
def fast_poll(monkeypatch):
    monkeypatch.setattr("trader_api_mcp.reconciliation.RETRY_DELAY_SECONDS", 0)


async def submit(backend, amount=4):
    intent = await backend.prepare_liquidation("42", amount, 120)
    result = await backend.execute_liquidation(intent.intent_id, intent.confirmation_token, True)
    return intent, result


@pytest.mark.parametrize("amount,remaining", [(4, 6), (10, 0)])
async def test_close_position_form_and_correlated_status(tmp_path, monkeypatch, amount, remaining):
    account = Account(after_submission=remaining or None, status=202, response={}, history=False)
    backend = backend_for(tmp_path, account)
    backend.start, backend.close = AsyncMock(), AsyncMock()
    monkeypatch.setattr("trader_api_mcp.server.TraderBackend", lambda _: backend)
    forms = []

    async def elicit(_ctx, params):
        forms.append(json.loads(params.message.split("```json\n")[1].split("\n```")[0]))
        return ElicitResult(action="accept", content={"approve": True})

    try:
        async with create_connected_server_and_client_session(
            create_server(backend.settings), elicitation_callback=elicit,
        ) as session:
            preview = await session.call_tool("close_position", {"request": {
                "action": "preview", "position_ref": "42", "amount": amount,
            }})
            assert not preview.isError, preview.content
            terms = preview.structuredContent["result"]
            assert terms["position_reduction"]["expected_remaining_amount"] == remaining
            assert {"intent_id", "confirmation_token"}.isdisjoint(terms)
            assert not account.submitted
            order_id = terms["client_order_id"]
            request = {"request": {"action": "submit", "client_order_id": order_id}}
            assert (await session.call_tool("submit_order", request)).isError
            assert not forms
            result = await session.call_tool("close_position", request)
            assert not result.isError, result.content
            assert result.structuredContent["result"]["state"] == "UNKNOWN"
            assert (await session.call_tool("close_position", request)).isError
            account.history = True
            result = await session.call_tool("get_execution_status", {"client_order_id": order_id})
            assert result.structuredContent["result"]["state"] == "EXECUTED"
        [form] = forms
        assert form["position_reduction"] == terms["position_reduction"]
        assert account.submitted == [{
            "clientOrderId": order_id, "orderNo": "42", "amount": amount, "priceMode": 1,
        }]
    finally:
        await backend._client.__aexit__(None, None, None)


@pytest.mark.parametrize("amount,after", [(4, 6), (10, None)])
@pytest.mark.parametrize("buy", [True, False])
@pytest.mark.parametrize("status,body", [(200, {"liqRef": "1001"}), (200, {}), (202, {}),
                                         (202, {"liqRef": "untrusted"}), (200, None),
                                         (202, {"type": "HEDGE", "ref": ["1001"], "fail": []}),
                                         (202, {"type": "HEDGE", "ref": [], "fail": []})])
@pytest.mark.contract_replay
async def test_exact_partial_and_full_reductions_use_one_submission(tmp_path, amount, after,
                                                                  buy, status, body):
    account = Account(buy=buy, after_submission=after, status=status, response=body)
    backend = backend_for(tmp_path, account)
    intent, result = await submit(backend, amount)
    assert result.state is ExecutionState.EXECUTED
    assert result.reference == "1001"
    assert result.confirmation_evidence == "MATCHED_POSITION_REDUCTION"
    evidence = result.details["position_reduction"]
    assert evidence["confirmed_closed_amount"] == amount
    assert evidence["observed_remaining_amount"] == (after or 0)
    assert evidence["expected_remaining_amount"] == (after or 0)
    assert len(account.submitted) == 1
    assert account.submitted[0] == {
        "clientOrderId": result.client_order_id, "orderNo": "42", "amount": amount, "priceMode": 1,
    }
    assert result.client_order_id == backend._intents[intent.intent_id].client_order_id
    assert account.positions()["positions"][-1]["ref"] == "99"
    assert "getOrderDetail" not in account.reads


@pytest.mark.parametrize("buy", [True, False])
@pytest.mark.parametrize("flag", [None, True, False])
@pytest.mark.contract_replay
async def test_202_close_matches_explicit_leg_ids_without_order_detail(tmp_path, buy, flag):
    account = Account(buy=buy, status=202, response={},
                      detail_overrides={"buyAsNewOrder": flag})
    _, result = await submit(backend_for(tmp_path, account))
    assert result.state is ExecutionState.EXECUTED
    assert result.details["position_reduction"]["correlation"] == "LIQUIDATION_CLIENT_ID"
    assert "getOrderDetail" not in account.reads
    assert len(account.submitted) == 1


@pytest.mark.parametrize("record,fields", [
    ("history", {"origClientOrderId": 222}),
    ("history", {"liqClientOrderId": 222}),
    ("detail", {"buyClientOrderId": 222}),
    ("detail", {"sellClientOrderId": 222}),
    ("detail", {"sellClientOrderId": None}),
    ("detail", {"sellOrderNo": "42"}),
])
async def test_conflicting_or_missing_liquidation_identity_stays_unknown(tmp_path, record, fields):
    account = Account(status=202, response={})
    if record == "history":
        account.history_overrides = fields
    else:
        account.detail_overrides = fields
    _, result = await submit(backend_for(tmp_path, account))
    assert result.state is ExecutionState.UNKNOWN
    assert result.details["position_reduction"]["confirmed_closed_amount"] is None
    assert len(account.submitted) == 1


async def test_receipt_cannot_override_conflicting_execution_client_id(tmp_path):
    account = Account(detail_overrides={"sellClientOrderId": 222})
    _, result = await submit(backend_for(tmp_path, account))
    assert result.state is ExecutionState.UNKNOWN
    assert len(account.submitted) == 1


async def test_detail_ids_can_match_when_history_does_not_report_ids(tmp_path):
    account = Account(status=202, response={}, history_overrides={
        "origClientOrderId": None, "liqClientOrderId": None,
    })
    _, result = await submit(backend_for(tmp_path, account))
    assert result.state is ExecutionState.EXECUTED
    assert result.details["position_reduction"]["correlation"] == "LIQUIDATION_CLIENT_ID"
    assert "getOrderDetail" not in account.reads
    assert len(account.submitted) == 1


async def test_preparation_signs_original_quantity_and_remainder(tmp_path):
    backend = backend_for(tmp_path, Account())
    intent = await backend.prepare_liquidation(" 42 ", 4, 120)
    reduction = intent.position_reduction
    assert reduction is not None
    assert (reduction.prior_amount, reduction.requested_close_amount,
            reduction.expected_remaining_amount) == (10, 4, 6)
    assert reduction.entry_client_order_id == "111"
    assert intent.contract == "EUR" and intent.side == "BUY"
    summary = approval_message(intent)
    assert all(field in summary for field in (
        "prior_amount", "requested_close_amount", "expected_remaining_amount", "CONTRACT_UNITS",
    ))
    restored = backend_for(tmp_path, Account())
    restored._load_journal()
    pending = restored._intents[intent.intent_id]
    restored._verify_pending(pending)
    assert pending.intent == intent
    assert pending.client_order_id == backend._intents[intent.intent_id].client_order_id


@pytest.mark.parametrize("amount", [True, 0, -1, float("nan"), float("inf"), 11, 1.5])
async def test_invalid_close_amount_cannot_prepare(tmp_path, amount):
    account = Account()
    backend = backend_for(tmp_path, account)
    with pytest.raises(ValueError):
        await backend.prepare_liquidation("42", amount, 120)
    assert not backend._intents and not account.submitted


@pytest.mark.parametrize("rules", [
    {}, {**RULES, "minTradeLot": None}, {**RULES, "minLotIncrementUnit": 0},
    {**RULES, "contractSize": True}, {**RULES, "enabled": False},
    {**RULES, "maxOrderLot": 3}, {**RULES, "minTradeLot": 4, "minLotIncrementUnit": 4},
])
async def test_incomplete_rules_and_invalid_residual_cannot_prepare(tmp_path, rules):
    backend = backend_for(tmp_path, Account())
    backend.contract_settings.return_value = [{"market": "EUR", **rules}]
    with pytest.raises(ValueError):
        await backend.prepare_liquidation("42", 4, 120)


@pytest.mark.parametrize("after", [6, None])
async def test_account_reduction_alone_does_not_prove_original_execution(tmp_path, after):
    account = Account(after_submission=after, response={}, history=False)
    backend = backend_for(tmp_path, account)
    _, result = await submit(backend, 4 if after else 10)
    assert result.state is ExecutionState.UNKNOWN
    assert result.details["position_reduction"]["observed_remaining_amount"] == (after or 0)
    assert result.details["position_reduction"]["confirmed_closed_amount"] is None
    assert result.details["position_reduction"]["correlation"] == "NONE"
    assert len(account.submitted) == 1


async def test_wrong_client_id_cannot_adopt_another_close(tmp_path):
    account = Account(response={}, wrong_order_client_id=True)
    _, result = await submit(backend_for(tmp_path, account))
    assert result.state is ExecutionState.UNKNOWN
    assert result.details["position_reduction"]["confirmed_closed_amount"] is None


@pytest.mark.parametrize("timestamp", [None, "invalid", "2026-01-01T00:00:00",
    "2020-01-01T00:00:00+00:00", (datetime.now(UTC) + timedelta(days=1)).isoformat()])
async def test_missing_or_outside_submission_time_cannot_match_no_ref_close(tmp_path, timestamp):
    account = Account(response={}, execution_time=timestamp)
    _, result = await submit(backend_for(tmp_path, account))
    assert result.state is ExecutionState.UNKNOWN
    assert result.details["position_reduction"]["confirmed_closed_amount"] is None
    assert len(account.submitted) == 1


async def test_later_reuse_of_trade_date_scoped_id_cannot_confirm_old_intent(tmp_path, monkeypatch):
    account = Account(response={}, history=False)
    backend = backend_for(tmp_path, account)
    intent, _ = await submit(backend)
    account.history = True
    account.execution_time = datetime.fromtimestamp(intent.expires_at + 86_400, UTC).isoformat()
    monkeypatch.setattr("trader_api_mcp.liquidation.time.time",
                        lambda: intent.expires_at + 86_401)
    result = await backend.refresh_execution_status(intent.intent_id)
    assert result.state is ExecutionState.UNKNOWN
    assert result.details["position_reduction"]["confirmed_closed_amount"] is None
    assert len(account.submitted) == 1


@pytest.mark.parametrize("after", [10, 5, None])
async def test_receipt_alone_cannot_confirm_wrong_remaining_amount(tmp_path, after):
    _, result = await submit(backend_for(tmp_path, Account(after_submission=after)))
    assert result.state is ExecutionState.UNKNOWN
    assert result.reference == "1001"
    assert result.confirmation_evidence == "NONE"


async def test_detail_404_with_position_present_is_not_full_close(tmp_path):
    account = Account(after_submission=10)
    backend = backend_for(tmp_path, account)
    intent = await backend.prepare_liquidation("42", 10, 120)
    account.detail_missing = True
    result = await backend.execute_liquidation(intent.intent_id, intent.confirmation_token, True)
    assert result.state is ExecutionState.REJECTED
    assert not account.submitted


@pytest.mark.parametrize("change", ["resize", "close", "identity", "rules", "account"])
async def test_changes_during_human_review_block_dispatch(tmp_path, change):
    account = Account()
    backend = backend_for(tmp_path, account)
    intent = await backend.prepare_liquidation("42", 4, 120)
    if change == "resize":
        account.remaining = 8
    elif change == "close":
        account.remaining = None
    elif change == "identity":
        backend.position_detail = AsyncMock(return_value={
            **account.position(), "clientOrderId": 222,
        })
    elif change == "rules":
        backend.contract_settings.return_value[0]["minLotIncrementUnit"] = 3
    else:
        backend.settings = replace(backend.settings, api_key="changed-account")
    if change == "account":
        with pytest.raises(PermissionError):
            await backend.execute_liquidation(intent.intent_id, intent.confirmation_token, True)
    else:
        result = await backend.execute_liquidation(
            intent.intent_id, intent.confirmation_token, True,
        )
        assert result.state is ExecutionState.REJECTED
    assert not account.submitted


@pytest.mark.parametrize("status", [404, 429, 502, 503])
@pytest.mark.parametrize("receipt", [True, False])
async def test_post_write_read_failure_keeps_unknown_and_original_id(tmp_path, status, receipt):
    account = Account(read_error=status, status=200 if receipt else 202,
                      response={"liqRef": "1001"} if receipt else {})
    backend = backend_for(tmp_path, account)
    intent, result = await submit(backend)
    assert result.state is ExecutionState.UNKNOWN
    assert result.reconciliation_attempts == 3
    assert len(account.submitted) == 1
    restarted = backend_for(tmp_path, account)
    restarted._load_journal()
    account.read_error = None
    recovered = await restarted.refresh_execution_status(intent.intent_id)
    assert recovered.state is ExecutionState.EXECUTED
    assert recovered.client_order_id == result.client_order_id
    assert await restarted.execute_liquidation(
        intent.intent_id, intent.confirmation_token, True,
    ) == recovered
    assert len(account.submitted) == 1


async def test_process_interruption_after_dispatch_reconciles_without_resubmission(tmp_path):
    account = Account(response={})
    backend = backend_for(tmp_path, account)
    intent = await backend.prepare_liquidation("42", 4, 120)
    original = account.request

    async def request(method, url, **kwargs):
        response = await original(method, url, **kwargs)
        if method == "POST":
            raise asyncio.CancelledError
        return response

    backend._client._request.side_effect = request
    with pytest.raises(asyncio.CancelledError):
        await backend.execute_liquidation(intent.intent_id, intent.confirmation_token, True)
    restarted = backend_for(tmp_path, account)
    restarted._load_journal()
    recovered = await restarted.refresh_execution_status(intent.intent_id)
    assert recovered.state is ExecutionState.EXECUTED
    assert recovered.details["position_reduction"]["confirmed_closed_amount"] == 4
    assert recovered.details["position_reduction"]["observed_remaining_amount"] == 6
    assert len(account.submitted) == 1


async def test_concurrent_calls_do_not_repeat_mutation(tmp_path):
    account = Account()
    backend = backend_for(tmp_path, account)
    intent = await backend.prepare_liquidation("42", 4, 120)
    await asyncio.gather(*[
        backend.execute_liquidation(intent.intent_id, intent.confirmation_token, True)
        for _ in range(2)
    ])
    assert len(account.submitted) == 1


async def test_changed_account_after_unknown_preserves_journal_and_does_not_read(tmp_path):
    account = Account(response={}, history=False)
    backend = backend_for(tmp_path, account)
    intent, _ = await submit(backend)
    before = backend._journal_path.read_bytes()
    restarted = TraderBackend(replace(backend.settings, api_key="changed-account"))
    restarted._load_journal()
    result = await restarted.refresh_execution_status(intent.intent_id)
    assert result.state is ExecutionState.UNKNOWN and result.next_safe_action == "MANUAL_REVIEW"
    assert restarted._journal_path.read_bytes() == before


async def test_legacy_unknown_does_not_infer_success_from_absence(tmp_path):
    backend = backend_for(tmp_path, Account(remaining=None))
    intent = OrderIntent(intent_id="old", confirmation_token="fixture", operation="liquidation",
                         contract="", order_ref="42", amount=10, expires_at=1)
    pending = _PendingIntent(intent=intent, client_order_id=555)
    backend._bind_pending(pending)
    backend._intents["old"] = pending
    backend._results["old"] = ExecutionResult(
        intent_id="old", operation="liquidation", state=ExecutionState.UNKNOWN, message="Submitted",
    )
    result = await backend.refresh_execution_status("old")
    assert result.state is ExecutionState.UNKNOWN and result.next_safe_action == "MANUAL_REVIEW"
    backend._client._request.assert_not_awaited()


async def test_tampered_reduction_does_not_dispatch(tmp_path):
    account = Account()
    backend = backend_for(tmp_path, account)
    intent = await backend.prepare_liquidation("42", 4, 120)
    pending = backend._intents[intent.intent_id]
    pending.intent.position_reduction.expected_remaining_amount = 5
    with pytest.raises(PermissionError):
        await backend.execute_liquidation(intent.intent_id, intent.confirmation_token, True)
    assert not account.submitted
    assert "position_reduction" in json.loads(backend._journal_path.read_text())["intents"][
        intent.intent_id
    ]["intent"]


@pytest.mark.parametrize("response", [DeclinedElicitation(), CancelledElicitation(),
                                       AcceptedElicitation(data=TradeConsent(approve=False))])
async def test_native_gate_denial_does_not_submit_liquidation(tmp_path, response):
    account = Account()
    backend = backend_for(tmp_path, account)
    intent = await backend.prepare_liquidation("42", 4, 120)
    ctx = SimpleNamespace(
        session=SimpleNamespace(
            client_params=SimpleNamespace(capabilities=SimpleNamespace(
                elicitation=SimpleNamespace(model_dump=lambda **_: {"form": {}}),
            )), _write_stream=SimpleNamespace(send=AsyncMock()),
        ), request_id="fixture-review", elicit=AsyncMock(return_value=response),
    )
    with pytest.raises(PermissionError, match="declined or cancelled"):
        await HumanApprovalGate(backend).execute(
            "liquidation", intent.intent_id, intent.confirmation_token, True, ctx,
        )
    ctx.elicit.assert_awaited_once()
    assert "expected_remaining_amount" in ctx.elicit.await_args.args[0]
    assert not account.submitted
    assert intent.intent_id not in backend._intents


async def test_401_refresh_cannot_dispatch_after_manual_resize(tmp_path):
    account = Account()
    backend = backend_for(tmp_path, account)
    intent = await backend.prepare_liquidation("42", 4, 120)
    original = account.request
    post_attempts = 0

    async def request(method, url, **kwargs):
        nonlocal post_attempts
        if method == "POST":
            post_attempts += 1
            account.remaining = 7
            raise ApiError("fixture unauthorized", status_code=401)
        return await original(method, url, **kwargs)

    backend._client._request.side_effect = request
    backend._client.access_token = AsyncMock(return_value="refreshed-fixture")
    result = await backend.execute_liquidation(intent.intent_id, intent.confirmation_token, True)
    assert result.state is ExecutionState.REJECTED
    assert post_attempts == 1 and not account.submitted


@pytest.mark.parametrize("malformed", [
    {"ref": 42}, {"ref": 42, "contract": "EUR", "amount": 6, "buySell": "true"},
    {"ref": 42, "contract": "EUR", "amount": True, "buySell": True},
])
async def test_malformed_snapshot_never_confirms_reduction(tmp_path, malformed):
    account = Account()
    backend = backend_for(tmp_path, account)
    backend._execution_positions = AsyncMock(return_value=[malformed])
    _, result = await submit(backend)
    assert result.state is ExecutionState.UNKNOWN
    assert result.details["position_reduction"]["confirmed_closed_amount"] is None


async def test_duplicate_snapshot_reference_never_confirms_reduction(tmp_path):
    account = Account()
    backend = backend_for(tmp_path, account)
    record = {"ref": 42, "contract": "EUR", "amount": 6, "buySell": True}
    backend._execution_positions = AsyncMock(return_value=[record, record])
    _, result = await submit(backend)
    assert result.state is ExecutionState.UNKNOWN
    assert result.last_check_error == "Read-back failed."


async def test_snapshot_disagrees_with_detail_keeps_unknown(tmp_path):
    account = Account(snapshot_amount=5)
    _, result = await submit(backend_for(tmp_path, account))
    assert result.state is ExecutionState.UNKNOWN
    assert result.details["position_reduction"]["observed_remaining_amount"] is None


@pytest.mark.parametrize("buy", [True, False])
@pytest.mark.parametrize("client_ids", [
    {"clientOrderId": 222}, {"client_order_id": "222"},
    {"clientOrderId": 111, "client_order_id": 222},
    {"clientOrderId": True}, {"clientOrderId": "invalid"},
])
async def test_snapshot_entry_id_conflict_cannot_confirm_reduction(tmp_path, buy, client_ids):
    account = Account(buy=buy, status=202, response={}, snapshot_client_ids=client_ids)
    _, result = await submit(backend_for(tmp_path, account))
    assert result.state is ExecutionState.UNKNOWN
    assert result.next_safe_action == "MANUAL_REVIEW"
    assert result.confirmation_evidence == "NONE"
    assert result.details["position_reduction"]["confirmed_closed_amount"] is None
    assert len(account.submitted) == 1


@pytest.mark.parametrize("client_ids", [
    {}, {"clientOrderId": None}, {"clientOrderId": 111}, {"client_order_id": "111"},
    {"clientOrderId": 111, "client_order_id": "111"},
])
async def test_snapshot_matching_or_unreported_entry_id_can_confirm_reduction(tmp_path, client_ids):
    account = Account(status=202, response={}, snapshot_client_ids=client_ids)
    _, result = await submit(backend_for(tmp_path, account))
    assert result.state is ExecutionState.EXECUTED
    assert result.details["position_reduction"]["confirmed_closed_amount"] == 4
    assert len(account.submitted) == 1


async def test_conflict_on_repeated_snapshot_read_cannot_confirm_reduction(tmp_path):
    account = Account(status=202, response={})
    backend = backend_for(tmp_path, account)
    original_read = backend._execution_positions
    reads = 0

    async def read_positions():
        nonlocal reads
        records = await original_read()
        reads += 1
        records[0]["clientOrderId"] = 111 if reads == 1 else 222
        return records

    backend._execution_positions = read_positions
    _, result = await submit(backend)
    assert reads == 2
    assert result.state is ExecutionState.UNKNOWN
    assert result.next_safe_action == "MANUAL_REVIEW"
    assert result.details["position_reduction"]["confirmed_closed_amount"] is None
    assert len(account.submitted) == 1


async def test_snapshot_identity_recovery_after_restart_does_not_resubmit(tmp_path):
    account = Account(status=202, response={}, snapshot_client_ids={"clientOrderId": 222})
    backend = backend_for(tmp_path, account)
    intent, unresolved = await submit(backend)
    assert unresolved.state is ExecutionState.UNKNOWN
    account.snapshot_client_ids = {"clientOrderId": 111}
    restarted = backend_for(tmp_path, account)
    restarted._load_journal()
    recovered = await restarted.refresh_execution_status(intent.intent_id)
    assert recovered.state is ExecutionState.EXECUTED
    assert recovered.client_order_id == unresolved.client_order_id
    assert recovered.details["position_reduction"]["confirmed_closed_amount"] == 4
    assert recovered.details["position_reduction"]["observed_remaining_amount"] == 6
    assert len(account.submitted) == 1
