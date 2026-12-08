import asyncio
import json
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import httpx
import pytest
from mcp.shared.memory import create_connected_server_and_client_session
from mcp.types import ElicitResult

from trader_api_mcp.approval import mutation_request
from trader_api_mcp.backend import TraderBackend
from trader_api_mcp.chat import (
    approval_text,
    execution_summary,
    permits_trade_preparation,
    tool_selection_block_reason,
)
from trader_api_mcp.client_consent import ReviewedIntentConsent
from trader_api_mcp.config import Settings
from trader_api_mcp.models import ExecutionState, Freshness, Quote
from trader_api_mcp.server import create_server
from trader_api_mcp.telegram_demo import EXECUTION_TOOLS, TelegramDemoError, TelegramDemoHost
from trader_api_mcp.trader_client import ApiError


def backend_for(tmp_path):
    backend = TraderBackend(Settings(
        environment="demo", api_key="test-key", username="test-user", trade_key="test-trade",
        web_proxy_url="https://wp.invalid", fxserver_rest_url="https://fx.invalid",
        fxserver_ws_url="wss://fx.invalid/ws", price_agent_ws_url="wss://pa.invalid/ws",
        chart_server_url="https://chart.invalid", enable_trading=True, require_confirmation=True,
        journal_path=str(tmp_path / "journal.json"),
    ))
    backend._client = SimpleNamespace(fxserver_url="https://fx.invalid", _web_api="https://wp.invalid")
    backend.contract_settings = AsyncMock(return_value=[{
        "market": "LLG ", "contractSize": 100, "minTradeLot": 0.1,
        "minLotIncrementUnit": 0.1, "maxOrderLot": 1,
    }])
    backend.latest_quote = AsyncMock(return_value=Quote(
        contract="LLG", bid=100, ask=100.5, price_tag_present=True,
        freshness=Freshness(status="FRESH"),
    ))
    submitted = None

    async def request(method, *args, **kwargs):
        nonlocal submitted
        if method == "POST":
            submitted = next(p.intent for p in backend._intents.values()
                             if p.client_order_id == kwargs["json"]["clientOrderId"])
            return httpx.Response(200, json={"orderNo": "42"})
        return httpx.Response(200, json=snapshot([record(backend, submitted)]))

    backend._authenticated_request = AsyncMock(wraps=request)
    return backend


async def prepare(backend, **changes):
    args = dict(contract=" llg ", amount=10, side="BUY", order_type="LIMIT", price=99)
    args.update(changes)
    return await backend.prepare_pending_order(**args)


async def execute(backend, intent):
    return await backend.execute_pending_order(intent.intent_id, intent.confirmation_token, True)


def record(backend, intent, **changes):
    fields = intent.details
    value = {
        "ref": 42, "clientOrderId": backend._intents[intent.intent_id].client_order_id,
        "contract": fields["contractCode"], "buyOrSell": fields["buyOrSell"],
        "amount": fields["amount"], "requestPrice": fields["price"],
        "limitOrStop": not fields["limitOrStop"], "good": fields["goodTill"],
    }
    for key, alias in (("takeProfitPrice", "takeProfitPrice"),
                       ("takeProfitGoodTill", "takeProfitGood"),
                       ("stopLossPrice", "stopLossPrice"), ("stopLossGoodTill", "stopLossGood")):
        if key in fields:
            value[alias] = fields[key]
    value.update(changes)
    return value


def snapshot(records, bucket="workingOrders"):
    return {key: records if key == bucket else [] for key in (
        "workingOrders", "executedOrders", "cancelledOrders",
    )}


@pytest.mark.parametrize("decision", ["accept", "decline"])
@pytest.mark.parametrize("tool", ["submit_pending_order", "submit_order"])
async def test_submit_pending_order_form_and_client_order_recovery(
    tmp_path, monkeypatch, decision, tool,
):
    backend = backend_for(tmp_path)
    backend.start = AsyncMock()
    backend.close = AsyncMock()
    monkeypatch.setattr("trader_api_mcp.server.TraderBackend", lambda _: backend)
    forms = []

    async def elicit(_ctx, params):
        forms.append(json.loads(params.message.split("```json\n")[1].split("\n```")[0]))
        if decision == "decline":
            return ElicitResult(action="decline")
        return ElicitResult(action="accept", content={"approve": True})

    async with create_connected_server_and_client_session(
        create_server(backend.settings), elicitation_callback=elicit,
    ) as session:
        response = await session.call_tool(tool, {"request": {
            "action": "preview", "contract": "LLG", "amount": 10, "side": "BUY",
            "order_type": "STOP", "price": 102, "good_till": 2, "stop_loss_price": 98,
        }})
        assert not response.isError, response.content
        preview = response.structuredContent["result"]
        order_id = preview["client_order_id"]
        assert {"intent_id", "confirmation_token"}.isdisjoint(preview)
        assert preview["order_type"] == "STOP"
        assert preview["price"] == 102 and preview["good_till"] == 2
        assert preview["stop_loss_price"] == 98 and preview["stop_loss_good_till"] == 2
        backend._authenticated_request.assert_not_awaited()
        saved = backend._intents[str(order_id)].intent
        backend._authenticated_request.side_effect = [
            httpx.Response(202, json={}), httpx.Response(200, json=snapshot([])),
        ]
        submit = {"request": {"action": "submit", "client_order_id": order_id}}
        wrong_tool = await session.call_tool("submit_market_order", submit)
        assert wrong_tool.isError and not forms
        changed = await session.call_tool(tool, {
            "request": {**submit["request"], "price": 103},
        })
        assert changed.isError and not forms
        result = await session.call_tool(tool, submit)
        assert result.isError == (decision == "decline")
        if decision == "accept":
            assert result.structuredContent["result"]["state"] == "UNKNOWN"
            post, read_back = backend._authenticated_request.await_args_list
            assert post.args[0] == "POST" and post.args[-1] == "addOrder"
            assert post.kwargs["json"] == mutation_request(saved, order_id)["body"]
            assert read_back.args[0] == "GET"
        else:
            backend._authenticated_request.assert_not_awaited()
        assert (await session.call_tool(tool, submit)).isError
    assert len(forms) == 1
    assert forms[0]["client_order_id"] == order_id
    assert forms[0]["details"] == saved.details
    assert {"intent_id", "confirmation_token"}.isdisjoint(forms[0])
    restarted = backend_for(tmp_path)
    restarted._load_journal()
    restarted._authenticated_request.side_effect = None
    restarted._authenticated_request.return_value = httpx.Response(
        200, json=snapshot([record(backend, saved)]),
    )
    result = await restarted.refresh_client_order_status(order_id)
    assert result is not None
    if decision == "accept":
        assert result.state == ExecutionState.EXECUTED
        assert result.details["order_status"] == "WORKING"
        restarted._authenticated_request.assert_awaited_once()
        assert restarted._authenticated_request.await_args.args[0] == "GET"
    else:
        assert result.state == ExecutionState.REJECTED
        restarted._authenticated_request.assert_not_awaited()


@pytest.mark.parametrize(("side", "order_type", "price"), [
    ("BUY", "LIMIT", 99), ("BUY", "STOP", 102),
    ("SELL", "LIMIT", 102), ("SELL", "STOP", 99),
])
async def test_prepare_maps_opening_order_types_without_submitting(
    tmp_path, side, order_type, price,
):
    backend = backend_for(tmp_path)
    intent = await prepare(backend, side=side, order_type=order_type, price=price, good_till=2)
    assert intent.operation == "pending_order"
    assert intent.account_binding.environment == "unverified"
    pending = backend._intents[intent.intent_id]
    assert mutation_request(intent, pending.client_order_id) == {
        "method": "POST", "path": "addOrder", "body": {
            "clientOrderId": pending.client_order_id, "contractCode": "LLG", "amount": 10,
            "buyOrSell": side == "BUY", "price": price, "limitOrStop": order_type == "LIMIT",
            "goodTill": 2, "close": False,
        },
    }
    assert intent.execution_price_source == "PENDING_ENTRY_PRICE"
    backend._authenticated_request.assert_not_awaited()


@pytest.mark.parametrize("changes", [
    {"price": 0}, {"price": float("nan")}, {"price": float("inf")}, {"price": True},
    {"amount": 0}, {"amount": 15}, {"amount": 110}, {"amount": float("nan")},
    {"side": "OTHER"}, {"order_type": "STOP_LIMIT"}, {"contract": "missing"},
    {"good_till": 3}, {"good_till": True}, {"good_till": 1.0},
    {"price": 101}, {"price": 100.5}, {"order_type": "STOP", "price": 99},
    {"side": "SELL", "price": 99}, {"side": "SELL", "order_type": "STOP", "price": 101},
    {"take_profit_price": 98}, {"stop_loss_price": 100},
    {"take_profit_price": 99}, {"stop_loss_price": float("inf")},
    {"take_profit_good_till": 1}, {"stop_loss_good_till": 2},
    {"take_profit_price": 110, "take_profit_good_till": 3},
])
async def test_invalid_pending_order_never_creates_approval_or_submits(tmp_path, changes):
    backend = backend_for(tmp_path)
    with pytest.raises(ValueError):
        await prepare(backend, **changes)
    assert not backend._intents
    assert not backend._journal_path.exists()
    backend._authenticated_request.assert_not_awaited()


async def test_stale_quote_cannot_prepare(tmp_path):
    backend = backend_for(tmp_path)
    backend.latest_quote.return_value.freshness.status = "STALE"
    with pytest.raises(ValueError, match="fresh"):
        await prepare(backend)
    backend._authenticated_request.assert_not_awaited()


@pytest.mark.parametrize("side", ["BUY", "SELL"])
async def test_protective_prices_and_expiry_are_shown_and_signed(tmp_path, side):
    backend = backend_for(tmp_path)
    intent = await prepare(
        backend, side=side, price=99 if side == "BUY" else 102, good_till=2,
        take_profit_price=110 if side == "BUY" else 90,
        stop_loss_price=90 if side == "BUY" else 110, stop_loss_good_till=1,
    )
    assert intent.details["takeProfitGoodTill"] == 2
    assert intent.details["stopLossGoodTill"] == 1
    summary = approval_text(intent.model_dump(), "en")
    assert "LIMIT" in summary
    assert "Day End" in summary
    assert "takeProfitPrice" in summary and "stopLossPrice" in summary
    assert "Expires (UTC)" in summary
    backend._intents[intent.intent_id].intent.details["stopLossPrice"] = 1
    with pytest.raises(PermissionError):
        await execute(backend, intent)
    backend._authenticated_request.assert_not_awaited()


async def test_success_and_concurrent_repeat_submit_once_with_stable_body(tmp_path):
    backend = backend_for(tmp_path)
    intent = await prepare(backend)
    results = await asyncio.gather(execute(backend, intent), execute(backend, intent))
    assert any(result.state is ExecutionState.EXECUTED for result in results)
    calls = [call for call in backend._authenticated_request.await_args_list
             if call.args[0] == "POST"]
    assert len(calls) == 1
    call = calls[0]
    assert call.args == ("POST", "https://fx.invalid", "addOrder")
    assert call.kwargs["json"] == mutation_request(
        intent, backend._intents[intent.intent_id].client_order_id,
    )["body"]
    assert results[-1].reference == "42"
    assert "not position or fill confirmation" in results[-1].message


@pytest.mark.parametrize(("status", "body"), [
    (200, None), (200, {}), (200, {"orderNo": ""}), (200, {"orderNo": True}),
    (200, {"ref": "42"}), (202, {"orderNo": "42"}), (202, {"type": "MANUAL"}),
])
@pytest.mark.contract_replay
async def test_missing_or_delayed_reference_uses_id_readback_not_another_write(
    tmp_path, status, body,
):
    backend = backend_for(tmp_path)
    intent = await prepare(backend)
    backend._authenticated_request.side_effect = [
        httpx.Response(status, json=body),
        httpx.Response(200, json=snapshot([record(backend, intent)])),
    ]
    result = await execute(backend, intent)
    assert result.state is ExecutionState.EXECUTED
    assert result.reconciled
    assert result.confirmation_evidence == "MATCHED_PENDING_ORDER"
    assert result.details["order_status"] == "WORKING"
    assert backend._authenticated_request.await_args_list[1].args[0] == "GET"
    await execute(backend, intent)
    assert backend._authenticated_request.await_count == 2


@pytest.mark.parametrize(("bucket", "status"), [
    ("executedOrders", "EXECUTED"), ("cancelledOrders", "CANCELLED"),
])
async def test_filled_or_cancelled_record_confirms_submission_not_current_working_state(
    tmp_path, bucket, status,
):
    backend = backend_for(tmp_path)
    intent = await prepare(backend)
    backend._authenticated_request.side_effect = [
        httpx.Response(202, json={}),
        httpx.Response(200, json=snapshot([record(backend, intent)], bucket)),
    ]
    result = await execute(backend, intent)
    assert result.state is ExecutionState.EXECUTED
    assert result.details["order_status"] == status


@pytest.mark.parametrize("change", [
    {"clientOrderId": None}, {"clientOrderId": -1}, {"contract": "OTHER"},
    {"amount": 100}, {"buyOrSell": False}, {"requestPrice": 98},
    {"limitOrStop": True}, {"good": 0}, {"close": True},
    {"requestPrice": True}, {"limitOrStop": "true"}, {"good": 1.0000000001},
])
async def test_non_matching_order_cannot_reconcile_and_survives_restart(tmp_path, change):
    backend = backend_for(tmp_path)
    intent = await prepare(backend)
    orders = snapshot([record(backend, intent, **change)])
    backend._authenticated_request.side_effect = [httpx.Response(200, json={}),
                                                httpx.Response(200, json=orders)]
    result = await execute(backend, intent)
    assert result.state is ExecutionState.UNKNOWN
    restarted = backend_for(tmp_path)
    restarted._load_journal()
    restarted._authenticated_request.return_value = httpx.Response(200, json=orders)
    result = await restarted.refresh_execution_status(intent.intent_id)
    assert result.state is ExecutionState.UNKNOWN
    assert result.client_order_id == backend._intents[intent.intent_id].client_order_id
    assert all(call.args[0] == "GET" for call in restarted._authenticated_request.await_args_list)


@pytest.mark.parametrize("malformed", [None, {}, {"workingOrders": []},
                                         snapshot([True]), snapshot([{}]),
                                         snapshot([{"ref": False}])])
async def test_malformed_readback_remains_unknown(tmp_path, malformed):
    backend = backend_for(tmp_path)
    intent = await prepare(backend)
    backend._authenticated_request.side_effect = [httpx.Response(200, json={}),
                                                httpx.Response(200, json=malformed)]
    result = await execute(backend, intent)
    assert result.state is ExecutionState.UNKNOWN
    assert result.last_check_error
    assert backend._journal_path.exists()


async def test_duplicate_id_or_multiple_matching_orders_cannot_cause_resubmission(tmp_path):
    backend = backend_for(tmp_path)
    intent = await prepare(backend)
    backend._authenticated_request.side_effect = ApiError(
        "duplicate", status_code=409, error_code="DUPLICATE_CLIENT_ORDER_ID",
    )
    result = await execute(backend, intent)
    assert result.state is ExecutionState.UNKNOWN
    backend._authenticated_request.side_effect = None
    backend._authenticated_request.return_value = httpx.Response(200, json=snapshot([
        record(backend, intent), record(backend, intent, ref=43),
    ]))
    result = await backend._reconcile_result(intent.intent_id, max_attempts=1)
    assert result.state is ExecutionState.UNKNOWN
    assert len([call for call in backend._authenticated_request.await_args_list
                if call.args[0] == "POST"]) == 1


async def test_partial_snapshot_cannot_confirm_even_if_matching_record_was_seen(tmp_path):
    backend = backend_for(tmp_path)
    intent = await prepare(backend)
    payload = snapshot([record(backend, intent)])
    payload["cancelledOrders"] = [False]
    backend._authenticated_request.side_effect = [httpx.Response(200, json={}),
                                                httpx.Response(200, json=payload)]
    result = await execute(backend, intent)
    assert result.state is ExecutionState.UNKNOWN


async def test_restart_with_changed_account_cannot_reconcile_pending_submission(tmp_path):
    backend = backend_for(tmp_path)
    intent = await prepare(backend)
    backend._record_submission(backend._intents[intent.intent_id])
    original = backend._journal_path.read_bytes()
    restarted = TraderBackend(replace(backend.settings, api_key="other-key"))
    restarted._load_journal()
    restarted._authenticated_request = AsyncMock()
    result = await restarted.refresh_execution_status(intent.intent_id)
    assert result.next_safe_action == "MANUAL_REVIEW"
    restarted._authenticated_request.assert_not_awaited()
    assert restarted._journal_path.read_bytes() == original


def test_telegram_maps_pending_approval_and_blocks_mixed_preparations():
    assert EXECUTION_TOOLS["prepare_pending_order"] == "execute_pending_order"
    assert tool_selection_block_reason(["prepare_pending_order", "prepare_cancel_order"], True)
    assert tool_selection_block_reason(["prepare_pending_order"], False)


async def test_pending_order_journal_contains_no_credentials(tmp_path):
    backend = backend_for(tmp_path)
    await prepare(backend)
    payload = json.loads(backend._journal_path.read_text())
    assert payload["intents"]
    assert backend.settings.api_key not in backend._journal_path.read_text()


@pytest.mark.parametrize(("error", "state"), [
    (ApiError("no funds", status_code=400), ExecutionState.REJECTED),
    (ApiError("gateway", status_code=502), ExecutionState.UNKNOWN),
    (ApiError("limited", status_code=429), ExecutionState.UNKNOWN),
    (ApiError("transport", transport_failure=True), ExecutionState.UNKNOWN),
    (TimeoutError(), ExecutionState.UNKNOWN),
])
async def test_error_results_are_retained_without_repeating_write(tmp_path, error, state):
    backend = backend_for(tmp_path)
    intent = await prepare(backend)
    backend._authenticated_request.side_effect = error
    result = await execute(backend, intent)
    assert result.state is state
    repeated = await execute(backend, intent)
    assert repeated == result
    assert sum(call.args[0] == "POST"
               for call in backend._authenticated_request.await_args_list) == 1
    saved = json.loads(backend._journal_path.read_text())["results"][intent.intent_id]
    assert saved["state"] == state


async def test_cancelled_submission_is_retained_then_read_only_reconciled_after_restart(tmp_path):
    backend = backend_for(tmp_path)
    intent = await prepare(backend)
    entered = asyncio.Event()

    async def interrupted_post(*args, **kwargs):
        assert args[0] == "POST"
        assert backend._results[intent.intent_id].state is ExecutionState.UNKNOWN
        entered.set()
        await asyncio.Event().wait()

    backend._authenticated_request.side_effect = interrupted_post
    task = asyncio.create_task(execute(backend, intent))
    await asyncio.wait_for(entered.wait(), 1)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert intent.intent_id not in backend._submission_in_progress
    restarted = backend_for(tmp_path)
    restarted._load_journal()
    restarted._authenticated_request.return_value = httpx.Response(
        200, json=snapshot([record(backend, intent)]),
    )
    result = await restarted.refresh_execution_status(intent.intent_id)
    assert result.state is ExecutionState.EXECUTED
    await execute(restarted, intent)
    restarted._authenticated_request.assert_awaited_once()
    assert restarted._authenticated_request.await_args.args[0] == "GET"


@pytest.mark.parametrize("changes", [
    {"takeProfitPrice": None}, {"takeProfitPrice": 111}, {"takeProfitGood": 0},
    {"stopLossPrice": None}, {"stopLossPrice": 89}, {"stopLossGood": 2},
])
async def test_protective_terms_must_match_before_confirmation(tmp_path, changes):
    backend = backend_for(tmp_path)
    intent = await prepare(backend, take_profit_price=110, stop_loss_price=90)
    backend._authenticated_request.side_effect = [
        httpx.Response(200, json={}),
        httpx.Response(200, json=snapshot([record(backend, intent, **changes)])),
    ]
    result = await execute(backend, intent)
    assert result.state is ExecutionState.UNKNOWN


async def test_conflicting_record_for_same_id_blocks_confirmation(tmp_path):
    backend = backend_for(tmp_path)
    intent = await prepare(backend)
    backend._authenticated_request.side_effect = [
        httpx.Response(202, json={}),
        httpx.Response(200, json=snapshot([
            record(backend, intent), record(backend, intent, ref=43, amount=100),
        ])),
    ]
    assert (await execute(backend, intent)).state is ExecutionState.UNKNOWN


@pytest.mark.parametrize("prompt", [
    "Prepare a BUY LIMIT for LLG at 99, amount 10. Show me the approval first.",
    "Prepare a pending order for LLG at 99.",
    "Prepare a stop order for LLG at 99.",
])
def test_explicit_pending_request_is_allowed_by_chat_policy(prompt):
    assert permits_trade_preparation(prompt)


@pytest.mark.parametrize("prompt", [
    "Explain how to prepare a pending order for LLG.",
    "Prepare a stop order for LLG but do not trade.",
    "Show me pending orders, do not prepare a trade.",
])
def test_information_request_does_not_allow_pending_preparation(prompt):
    assert not permits_trade_preparation(prompt)


@pytest.mark.parametrize("prefix", ["Can I", "Could I", "Is it possible to"])
@pytest.mark.parametrize("action", [
    "place a pending order", "prepare a stop order", "submit a limit order",
])
def test_pending_capability_question_cannot_prepare_an_order(prefix, action):
    prompt = f"{prefix} {action} for LLG?"
    allowed = permits_trade_preparation(prompt)
    assert not allowed
    assert tool_selection_block_reason(["prepare_pending_order"], allowed)


@pytest.mark.parametrize("prompt", [
    "Please place a pending order for LLG at 99, amount 10, for my approval.",
    "Prepare a stop order for LLG at 102, amount 10; do not execute it.",
    "Submit a limit order for LLG at 99, amount 10 after showing me the approval.",
])
def test_explicit_pending_instruction_still_allows_preparation(prompt):
    assert permits_trade_preparation(prompt)
    assert tool_selection_block_reason(["execute_pending_order"], True)


async def test_telegram_pending_preparation_requires_matching_approval_before_execution(
    tmp_path, monkeypatch,
):
    intent = await prepare(backend_for(tmp_path), take_profit_price=110, stop_loss_price=90)
    host = object.__new__(TelegramDemoHost)
    host.consent = ReviewedIntentConsent()
    host.session = SimpleNamespace(call_tool=AsyncMock(return_value=SimpleNamespace(
        isError=False, structuredContent=intent.model_dump(),
    )))
    host.telegram = SimpleNamespace(
        send_message=AsyncMock(return_value=789), answer_callback=AsyncMock(),
    )
    host.pending = {}
    host.allowed_users = frozenset({2})
    host.approval_ttl = 120
    host.endpoint = "https://model.invalid"
    host.api_key, host.model = "test-model-key", "test"
    host.reasoning_effort, host.tools = "low", []
    response = {"output": [{"type": "function_call", "name": "prepare_pending_order",
                            "arguments": "{}", "call_id": "prepare-call"}]}
    await host._continue_until_answer(1, 2, response, [], "en", True)
    host.session.call_tool.assert_awaited_once_with("prepare_pending_order", {})
    pending_id, pending = next(iter(host.pending.items()))
    assert pending.execute_tool == "execute_pending_order"
    assert pending.message_id == 789
    summary = host.telegram.send_message.await_args.args[1]
    assert "LIMIT" in summary and "takeProfitPrice" in summary and "stopLossPrice" in summary
    assert intent.confirmation_token not in summary
    assert intent.confirmation_token not in str(pending.conversation)

    model = Mock(return_value={"output": [{
        "type": "function_call", "name": "execute_pending_order",
        "arguments": '{"intent_id":"foreign-id","confirmation_token":"foreign-token"}',
        "call_id": "execute-call",
    }]})
    monkeypatch.setattr("trader_api_mcp.telegram_demo._continuation_request", model)
    callback = {"id": "callback", "from": {"id": 2},
                "message": {"chat": {"id": 1}, "message_id": 789},
                "data": f"approve:{pending_id}"}
    host.session.call_tool.return_value.structuredContent = {
        "state": "EXECUTED", "message": "Submission accepted; not fill confirmation.",
        "operation": "pending_order", "reference": "42",
    }
    await host._handle_callback(callback)
    host.session.call_tool.assert_awaited_with("execute_pending_order", {
        "intent_id": intent.intent_id, "confirmation_token": intent.confirmation_token,
        "approved": True,
    })
    assert "not fill confirmation" in host.telegram.send_message.await_args.args[1]
    await host._handle_callback(callback)
    assert host.session.call_tool.await_count == 2


@pytest.mark.parametrize("message_id", [None, True, 0, "789"])
async def test_unverified_telegram_approval_message_does_not_leave_a_pending_grant(
    tmp_path, message_id,
):
    intent = await prepare(backend_for(tmp_path))
    host = object.__new__(TelegramDemoHost)
    host.session = SimpleNamespace(call_tool=AsyncMock(return_value=SimpleNamespace(
        isError=False, structuredContent=intent.model_dump(),
    )))
    host.telegram = SimpleNamespace(send_message=AsyncMock(return_value=message_id))
    host.pending = {}
    response = {"output": [{"type": "function_call", "name": "prepare_pending_order",
                            "arguments": "{}", "call_id": "prepare"}]}
    with pytest.raises(TelegramDemoError, match="message ID"):
        await host._continue_until_answer(1, 2, response, [], "en", True)
    assert not host.pending
    host.session.call_tool.assert_awaited_once_with("prepare_pending_order", {})


def test_pending_execution_summary_preserves_submission_vs_fill_message():
    message = "Pending order accepted; this is not fill confirmation."
    summary = execution_summary({"state": "EXECUTED", "message": message}, "en")
    assert message in summary


async def test_client_ids_are_unique_under_concurrent_preparation_and_after_restart(tmp_path):
    backend = backend_for(tmp_path)
    with patch("trader_api_mcp.backend.secrets.randbelow", side_effect=[123, 123, 124]):
        first, second = await asyncio.gather(prepare(backend), prepare(backend))
    assert backend._intents[first.intent_id].client_order_id == 124
    assert backend._intents[second.intent_id].client_order_id == 125
    restarted = backend_for(tmp_path)
    restarted._load_journal()
    with patch("trader_api_mcp.backend.secrets.randbelow", side_effect=[123, 124, 125]):
        third = await prepare(restarted)
    assert restarted._intents[third.intent_id].client_order_id == 126


async def test_exhausted_client_id_allocation_preserves_existing_journal(tmp_path):
    backend = backend_for(tmp_path)
    with patch("trader_api_mcp.backend.secrets.randbelow", return_value=123):
        await prepare(backend)
        original = backend._journal_path.read_bytes()
        with pytest.raises(ValueError, match="unique client order ID"):
            await prepare(backend)
    assert backend._journal_path.read_bytes() == original
    assert len(backend._intents) == 1


async def test_legacy_duplicate_intent_cannot_claim_the_original_order(tmp_path):
    backend = backend_for(tmp_path)
    first, second = await prepare(backend), await prepare(backend)
    await execute(backend, first)
    # Reproduce a journal created before ID uniqueness was enforced.
    pending = backend._intents[second.intent_id]
    pending.client_order_id = backend._intents[first.intent_id].client_order_id
    backend._bind_pending(pending)
    backend._authenticated_request.side_effect = ApiError(
        "duplicate", status_code=409, error_code="DUPLICATE_CLIENT_ORDER_ID",
    )
    assert (await execute(backend, second)).state is ExecutionState.UNKNOWN
    backend._authenticated_request.side_effect = None
    backend._authenticated_request.return_value = httpx.Response(
        200, json=snapshot([record(backend, first)]),
    )
    result = await backend._reconcile_result(second.intent_id, max_attempts=1)
    assert result.state is ExecutionState.UNKNOWN
    assert result.reference is None


@pytest.mark.parametrize("status", [200, 202])
async def test_another_intent_cannot_claim_a_confirmed_pending_order_reference(tmp_path, status):
    backend = backend_for(tmp_path)
    first, second = await prepare(backend), await prepare(backend)
    await execute(backend, first)
    backend._authenticated_request.side_effect = [
        httpx.Response(status, json={"orderNo": "42"}),
        httpx.Response(200, json=snapshot([record(backend, second)])),
    ]
    result = await execute(backend, second)
    assert result.state is ExecutionState.UNKNOWN
    assert result.reference is None


@pytest.mark.parametrize(("bucket", "order_type"), [
    ("workingOrders", 1), ("executedOrders", 2), ("cancelledOrders", 3),
])
async def test_documented_order_summary_requires_matching_detail(tmp_path, bucket, order_type):
    backend = backend_for(tmp_path)
    intent = await prepare(backend, take_profit_price=110, stop_loss_price=90)
    detail = record(backend, intent)
    summary = {key: detail[key] for key in (
        "ref", "contract", "amount", "requestPrice", "clientOrderId",
    )}
    summary["buySell"] = detail["buyOrSell"]
    # Correlation comes from the summary extension; the documented detail has no ID.
    detail.pop("clientOrderId")
    backend._authenticated_request.side_effect = [
        httpx.Response(202, json={}),
        httpx.Response(200, json=snapshot([summary], bucket)),
        httpx.Response(200, json=detail),
    ]
    result = await execute(backend, intent)
    assert result.state is ExecutionState.EXECUTED
    assert result.reference == "42"
    call = backend._authenticated_request.await_args_list[-1]
    assert call.args == ("GET", "https://wp.invalid", "getOrderDetail")
    assert call.kwargs["params"] == {"ref": "42", "type": str(order_type)}


@pytest.mark.parametrize("changes", [
    {"ref": 43}, {"clientOrderId": 999999}, {"buyOrSell": False},
    {"limitOrStop": True}, {"good": 0}, {"takeProfitPrice": 111},
])
async def test_summary_cannot_confirm_conflicting_order_detail(tmp_path, changes):
    backend = backend_for(tmp_path)
    intent = await prepare(backend, take_profit_price=110)
    detail = record(backend, intent)
    summary = {key: detail[key] for key in (
        "ref", "contract", "amount", "requestPrice", "clientOrderId",
    )}
    summary["buySell"] = detail["buyOrSell"]
    detail.update(changes)
    backend._record_submission(backend._intents[intent.intent_id])
    backend._submission_in_progress.clear()
    backend._authenticated_request.side_effect = [
        httpx.Response(200, json=snapshot([summary])), httpx.Response(200, json=detail),
    ]
    result = await backend._reconcile_result(intent.intent_id, max_attempts=1)
    assert result.state is ExecutionState.UNKNOWN
    assert result.reference is None


@pytest.mark.parametrize("prompt", [
    "Do not prepare a pending order. Just show my account state.",
    "Do not place a stop order. Show working orders only.",
    "Don't submit a limit order. Show my balance.",
    "I do not want to prepare a pending order for LLG.",
    "Never place a pending order for LLG.",
    "Show my balance without preparing a pending order.",
    "Do not execute the order. Just show my account state.",
    "Don't execute the order; show current positions.",
])
def test_negated_pending_order_actions_never_allow_preparation(prompt):
    assert not permits_trade_preparation(prompt)


@pytest.mark.parametrize("prompt", [
    "Prepare a BUY LIMIT for LLG amount 10 at 99. Do not execute it.",
    "Prepare a pending order for LLG at 99 without executing it.",
])
def test_preparation_only_request_allows_approval_but_not_execution(prompt):
    assert permits_trade_preparation(prompt)
    assert tool_selection_block_reason(["execute_pending_order"], True)


@pytest.mark.parametrize("detail", [
    None, {}, ApiError("not visible", status_code=404), ApiError("gateway", status_code=503),
])
async def test_unavailable_detail_retains_unknown_without_resubmitting(tmp_path, detail):
    backend = backend_for(tmp_path)
    intent = await prepare(backend)
    summary = record(backend, intent)
    summary["buySell"] = summary.pop("buyOrSell")
    summary.pop("limitOrStop")
    summary.pop("good")
    backend._record_submission(backend._intents[intent.intent_id])
    backend._submission_in_progress.clear()
    backend._authenticated_request.return_value = httpx.Response(200, json=snapshot([summary]))
    backend.order_detail = AsyncMock(
        side_effect=detail if isinstance(detail, ApiError) else None, return_value=detail,
    )
    result = await backend._reconcile_result(intent.intent_id, max_attempts=1)
    assert result.state is ExecutionState.UNKNOWN
    assert result.reference is None
    assert result.next_safe_action == "CHECK_EXECUTION_STATUS"
    assert all(call.args[0] == "GET" for call in backend._authenticated_request.await_args_list)


async def test_confirmed_reference_ownership_survives_restart(tmp_path):
    backend = backend_for(tmp_path)
    first, second = await prepare(backend), await prepare(backend)
    await execute(backend, first)
    backend._record_submission(backend._intents[second.intent_id])
    restarted = backend_for(tmp_path)
    restarted._load_journal()
    restarted._authenticated_request.return_value = httpx.Response(
        200, json=snapshot([record(restarted, second)]),
    )
    result = await restarted._reconcile_result(second.intent_id, max_attempts=1)
    assert result.state is ExecutionState.UNKNOWN
    assert result.reference is None


async def test_conflicting_summary_side_aliases_cannot_confirm_submission(tmp_path):
    backend = backend_for(tmp_path)
    intent = await prepare(backend)
    backend._record_submission(backend._intents[intent.intent_id])
    backend._submission_in_progress.clear()
    backend._authenticated_request.return_value = httpx.Response(
        200, json=snapshot([record(backend, intent, buySell=False)]),
    )
    result = await backend._reconcile_result(intent.intent_id, max_attempts=1)
    assert result.state is ExecutionState.UNKNOWN


async def test_reference_claimed_during_detail_read_cannot_confirm_twice(tmp_path):
    backend = backend_for(tmp_path)
    first, second = await prepare(backend), await prepare(backend)
    detail = record(backend, first)
    summary = dict(detail)
    summary["buySell"] = summary.pop("buyOrSell")
    summary.pop("limitOrStop")
    summary.pop("good")
    backend._record_submission(backend._intents[first.intent_id])
    backend._submission_in_progress.clear()
    reading_detail, release_detail = asyncio.Event(), asyncio.Event()

    async def read_detail(*args):
        reading_detail.set()
        await release_detail.wait()
        return detail

    backend.order_detail = AsyncMock(side_effect=read_detail)
    backend._authenticated_request.return_value = httpx.Response(200, json=snapshot([summary]))
    reconciling = asyncio.create_task(backend._reconcile_result(first.intent_id, max_attempts=1))
    try:
        await asyncio.wait_for(reading_detail.wait(), 1)
        backend._authenticated_request.side_effect = [
            httpx.Response(200, json={"orderNo": "42"}),
            httpx.Response(200, json=snapshot([record(backend, second)])),
        ]
        assert (await execute(backend, second)).state is ExecutionState.EXECUTED
    finally:
        release_detail.set()
        result = await asyncio.wait_for(reconciling, 1)
    assert result.state is ExecutionState.UNKNOWN
    assert result.reference is None


async def test_partial_enriched_summary_fetches_missing_protective_detail(tmp_path):
    backend = backend_for(tmp_path)
    intent = await prepare(backend, take_profit_price=110)
    detail = record(backend, intent)
    summary = dict(detail)
    summary["buySell"] = summary.pop("buyOrSell")
    summary.pop("takeProfitPrice")
    summary.pop("takeProfitGood")
    backend._authenticated_request.side_effect = [
        httpx.Response(202, json={}),
        httpx.Response(200, json=snapshot([summary])), httpx.Response(200, json=detail),
    ]
    result = await execute(backend, intent)
    assert result.state is ExecutionState.EXECUTED
    assert backend._authenticated_request.await_args.args[-1] == "getOrderDetail"


@pytest.mark.parametrize("price,expected", [(99, ExecutionState.EXECUTED),
                                           (98, ExecutionState.UNKNOWN)])
async def test_200_receipt_without_read_model_client_id_still_requires_complete_terms(
    tmp_path, price, expected,
):
    backend = backend_for(tmp_path)
    intent = await prepare(backend, take_profit_price=110)
    detail = record(backend, intent, requestPrice=price)
    detail.pop("clientOrderId")
    summary = {key: detail[key] for key in ("ref", "contract", "amount", "requestPrice")}
    summary["buySell"] = True
    backend._authenticated_request.side_effect = [
        httpx.Response(200, json={"orderNo": "42"}),
        httpx.Response(200, json=snapshot([summary])),
        httpx.Response(200, json=detail),
    ]
    result = await execute(backend, intent)
    assert result.state is expected
    assert sum(call.args[0] == "POST"
               for call in backend._authenticated_request.await_args_list) == 1
