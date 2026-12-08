import asyncio
import json
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from mcp.shared.memory import create_connected_server_and_client_session
from mcp.types import ElicitResult

from trader_api_mcp.backend import TraderBackend
from trader_api_mcp.config import Settings
from trader_api_mcp.market_data import ObservedPriceSession
from trader_api_mcp.market_orders import assess_protection, market_protection_fields
from trader_api_mcp.models import ExecutionState, Freshness, Quote
from trader_api_mcp.server import create_server
from trader_api_mcp.trader_client import ApiError, TraderApiClient


def quote(**changes):
    return Quote(
        contract="LLG", bid=100, ask=100.5, price_tag_present=True,
        freshness=Freshness(status="FRESH"),
    ).model_copy(update=changes)


@pytest.fixture
async def sandbox(tmp_path, monkeypatch):
    monkeypatch.setattr("trader_api_mcp.reconciliation.RETRY_DELAY_SECONDS", 0)
    settings = Settings(
        environment="demo", api_key="test-key", username="user", trade_key="trade",
        web_proxy_url="https://webproxy.invalid", fxserver_rest_url="https://fxserver.invalid",
        fxserver_ws_url="wss://fxserver.invalid", price_agent_ws_url="wss://price.invalid",
        chart_server_url="https://chart.invalid", enable_trading=True,
        require_confirmation=True, journal_path=str(tmp_path / "journal.json"),
    )
    client = TraderApiClient(
        web_proxy_url=settings.web_proxy_url, fxserver_url=settings.fxserver_rest_url,
        chart_server_url=settings.chart_server_url, api_key=settings.api_key,
    )
    client._auth_headers = AsyncMock(return_value={"Authorization": "Bearer test-access"})
    backend = TraderBackend(settings)
    backend._client = client
    backend.contract_settings = AsyncMock(return_value=[{
        "market": "LLG", "contractSize": 100, "minTradeLot": 0.1,
        "minLotIncrementUnit": 0.1, "tradable": True,
    }])
    backend.latest_quote = AsyncMock(return_value=quote())
    state = SimpleNamespace(
        response=httpx.Response(200, json={"dealRef": "42"}),
        positions=[], orders={}, publish=True, detail_overrides={}, detail_error=None,
        submitted=None, detail=None, order_details={},
    )

    async def request(method, url, **kwargs):
        if method == "POST":
            assert url == "https://fxserver.invalid/addDeal"
            assert kwargs["headers"] == {"Authorization": "Bearer test-access"}
            state.submitted = dict(kwargs["json"])
            state.detail = {
                "orderNo": 42, "contractCode": state.submitted["contractCode"],
                "amount": state.submitted["amount"], "buyOrSell": state.submitted["buyOrSell"],
                "clientOrderId": state.submitted["clientOrderId"],
                **{key: value for key, value in state.submitted.items()
                   if key.startswith(("takeProfit", "stopLoss"))},
            }
            if state.publish:
                state.positions.append(dict(state.detail))
            if isinstance(state.response, Exception):
                raise state.response
            return state.response
        if url.endswith("/getPositionToday"):
            return httpx.Response(200, json={"positions": state.positions})
        if url.endswith("/getOrderToday"):
            return httpx.Response(200, json=state.orders)
        if url.endswith("/getOrderDetail"):
            assert kwargs["params"]["type"] == "1"
            assert kwargs["headers"] == {"Authorization": "Bearer test-access"}
            return httpx.Response(200, json=state.order_details.get(kwargs["params"]["ref"]))
        if url.endswith("/positionDetail"):
            if state.detail_error is not None:
                raise state.detail_error
            assert kwargs["params"]["ref"] == "42"
            return httpx.Response(200, json=dict(state.detail, **state.detail_overrides))
        raise AssertionError(f"Unexpected route: {url}")

    client._request = AsyncMock(side_effect=request)
    try:
        yield backend, client, state
    finally:
        await client.__aexit__(None, None, None)


async def prepare(backend, **options):
    return await backend.prepare_market_order(
        "LLG", 10, "BUY", 120, take_profit_price=110, stop_loss_price=90, **options,
    )


async def execute(backend, intent, approved=True):
    return await backend.execute_market_order(intent.intent_id, intent.confirmation_token, approved)


def writes(client):
    return [call for call in client._request.await_args_list if call.args[0] == "POST"]


@pytest.mark.contract_replay
@pytest.mark.parametrize("protected", [False, True])
async def test_market_netting_receipt_survives_journal_reload(sandbox, protected):
    backend, client, state = sandbox
    if protected:
        intent = await prepare(backend)
    else:
        intent = await backend.prepare_market_order("LLG", 10, "BUY", 120)
    state.publish = False
    state.response = httpx.Response(200, json={"netting": True, "liquidateRef": "813"})

    result = await execute(backend, intent)
    assert result.details["liquidation_reference"] == "813"
    assert result.details["netting"] is True
    assert result.confirmation_evidence == "BACKEND_REFERENCE"
    assert result.reference is None
    assert result.state == (ExecutionState.UNKNOWN if protected else ExecutionState.EXECUTED)
    assert result.next_safe_action == ("MANUAL_REVIEW" if protected else "NONE")
    if protected:
        assert result.protection.status == "UNKNOWN"
        assert result.protection.requested == intent.details

    reads_and_writes = list(client._request.await_args_list)
    restarted = TraderBackend(backend.settings)
    restarted._client = client
    restarted._load_journal()
    assert await restarted.refresh_client_order_status(result.client_order_id) == result
    assert await execute(restarted, intent) == result
    assert client._request.await_args_list == reads_and_writes
    assert len(writes(client)) == 1
    assert not any(call.args[1].endswith(("/getOrderToday", "/positionDetail"))
                   for call in reads_and_writes)


@pytest.mark.parametrize(("side", "tp", "sl"), [("BUY", 110, 90), ("SELL", 90, 110)])
@pytest.mark.parametrize("duration", [0, 1, 2])
async def test_one_atomic_request_verifies_all_protection_and_never_resubmits(
    sandbox, side, tp, sl, duration,
):
    backend, client, state = sandbox
    intent = await backend.prepare_market_order(
        " llg ", 10, side, 120, take_profit_price=tp, stop_loss_price=sl,
        take_profit_good_till=duration, stop_loss_good_till=duration,
    )
    assert intent.account_binding.environment == "unverified"
    assert intent.execution_price_source == "SERVER_LATEST_PRICE"
    assert intent.request_hash
    assert writes(client) == []
    result = await execute(backend, intent)
    assert state.submitted == {
        "clientOrderId": result.client_order_id, "priceMode": 1,
        "contractCode": "LLG", "amount": 10, "buyOrSell": side == "BUY",
        "takeProfitPrice": tp, "takeProfitGoodTill": duration,
        "stopLossPrice": sl, "stopLossGoodTill": duration,
    }
    assert result.state == ExecutionState.EXECUTED
    assert result.reference == "42"
    assert result.confirmation_evidence == "MATCHED_POSITION_PROTECTION"
    assert result.protection.status == "VERIFIED"
    assert result.protection.requested == result.protection.observed == intent.details
    assert result.protection.checked_at_ms > 0
    assert await execute(backend, intent) == result
    assert len(writes(client)) == 1


@pytest.mark.parametrize("field", ["take_profit_price", "stop_loss_price"])
async def test_single_protection_has_explicit_cancel_expiry(sandbox, field):
    backend, client, state = sandbox
    intent = await backend.prepare_market_order(
        "LLG", 10, "BUY", 120, **{field: 110 if field.startswith("take") else 90},
    )
    result = await execute(backend, intent)
    assert result.state == ExecutionState.EXECUTED
    prefix = "takeProfit" if field.startswith("take") else "stopLoss"
    assert intent.details == {prefix + "Price": 110 if prefix == "takeProfit" else 90,
                              prefix + "GoodTill": 1}
    assert state.submitted[prefix + "GoodTill"] == 1
    assert len(writes(client)) == 1


@pytest.mark.parametrize("options", [
    {"take_profit_price": 0}, {"stop_loss_price": -1}, {"take_profit_price": True},
    {"take_profit_price": float("nan")}, {"stop_loss_price": float("inf")},
    {"take_profit_price": 100.5}, {"stop_loss_price": 100},
    {"take_profit_good_till": 1}, {"stop_loss_good_till": 2},
    {"take_profit_price": 110, "take_profit_good_till": True},
    {"stop_loss_price": 90, "stop_loss_good_till": 3},
])
async def test_invalid_protection_cannot_prepare_or_write(sandbox, options):
    backend, client, _ = sandbox
    with pytest.raises(ValueError):
        await backend.prepare_market_order("LLG", 10, "BUY", 120, **options)
    assert not backend._intents
    assert writes(client) == []


@pytest.mark.parametrize("amount", [0, -1, True, float("inf"), float("nan"), 5])
async def test_invalid_amount_cannot_write(sandbox, amount):
    backend, client, _ = sandbox
    with pytest.raises(ValueError):
        await backend.prepare_market_order("LLG", amount, "BUY", 120, stop_loss_price=90)
    assert writes(client) == []


@pytest.mark.parametrize("change", [
    {"freshness": Freshness(status="STALE")}, {"contract": "USDJPY"},
    {"bid": 0}, {"ask": 99}, {"bid": float("nan")},
])
async def test_invalid_quote_blocks_preparation_and_prewrite_recheck(sandbox, change):
    backend, client, _ = sandbox
    intent = await prepare(backend)
    backend.latest_quote.return_value = quote(**change)
    with pytest.raises(ValueError):
        await prepare(backend)
    with pytest.raises(ValueError):
        await execute(backend, intent)
    assert writes(client) == []
    assert intent.intent_id not in backend._results


async def test_protection_crossed_during_snapshot_is_not_submitted(sandbox):
    backend, client, _ = sandbox
    intent = await prepare(backend)

    async def delayed_snapshot():
        backend.latest_quote.return_value = quote(bid=110, ask=110.5)
        return []

    backend._execution_positions = AsyncMock(side_effect=delayed_snapshot)
    with pytest.raises(ValueError, match="above ask"):
        await execute(backend, intent)
    assert writes(client) == []


@pytest.mark.parametrize("failure", ["denied", "token", "expired", "changed", "account", "policy"])
async def test_exact_protected_approval_guards_produce_zero_writes(sandbox, failure, monkeypatch):
    backend, client, _ = sandbox
    intent = await prepare(backend)
    token = intent.confirmation_token
    if failure == "token":
        token = "foreign-token"
    elif failure == "expired":
        monkeypatch.setattr("trader_api_mcp.backend.time.time", lambda: intent.expires_at + 1)
    elif failure == "changed":
        backend._intents[intent.intent_id].intent.details["stopLossGoodTill"] = 2
    elif failure == "account":
        backend.settings = replace(backend.settings, api_key="other-account-key")
    elif failure == "policy":
        backend.settings = replace(backend.settings, enable_trading=False)
    with pytest.raises((PermissionError, ValueError)):
        await backend.execute_market_order(intent.intent_id, token, failure != "denied")
    assert writes(client) == []


@pytest.mark.parametrize("failure", ["expiry", "policy", "terms"])
async def test_snapshot_cannot_bypass_final_approval_check(sandbox, failure, monkeypatch):
    backend, client, _ = sandbox
    intent = await prepare(backend)

    async def snapshot():
        if failure == "expiry":
            monkeypatch.setattr("trader_api_mcp.backend.time.time", lambda: intent.expires_at + 1)
        elif failure == "policy":
            backend.settings = replace(backend.settings, enable_trading=False)
        else:
            backend._intents[intent.intent_id].intent.details["stopLossPrice"] = 80
        return []

    backend._execution_positions = AsyncMock(side_effect=snapshot)
    with pytest.raises((PermissionError, ValueError)):
        await execute(backend, intent)
    assert writes(client) == []


@pytest.mark.parametrize("value", [None, "90", True])
async def test_missing_or_invalid_protection_is_unknown_until_readback(sandbox, value):
    backend, client, state = sandbox
    intent = await prepare(backend)
    state.detail_overrides = {"stopLossPrice": value}
    result = await execute(backend, intent)
    assert result.state == ExecutionState.UNKNOWN
    assert result.reference == "42"
    assert result.details["entry_confirmation"] == "BACKEND_REFERENCE"
    assert result.protection.status == "UNKNOWN"
    assert result.next_safe_action == "CHECK_EXECUTION_STATUS"
    state.detail_overrides.clear()
    result = await backend.refresh_execution_status(intent.intent_id)
    assert result.state == ExecutionState.EXECUTED
    assert len(writes(client)) == 1


@pytest.mark.parametrize("overrides", [
    {"stopLossPrice": 0}, {"takeProfitPrice": 111}, {"stopLossGoodTill": 2},
    {"stopLossPrice": 0, "takeProfitGoodTill": None},
])
async def test_protection_mismatch_preserves_entry_and_requires_manual_review(sandbox, overrides):
    backend, client, state = sandbox
    intent = await prepare(backend)
    state.detail_overrides = overrides
    result = await execute(backend, intent)
    assert result.state == ExecutionState.UNKNOWN
    assert result.reference == "42"
    assert result.protection.status == "MISMATCH"
    assert result.next_safe_action == "MANUAL_REVIEW"
    assert result.retry_after_seconds is None
    assert len(writes(client)) == 1
    assert await execute(backend, intent) == result


async def test_unresolved_mismatch_remains_manual_review_when_a_later_read_fails(sandbox):
    backend, client, state = sandbox
    intent = await prepare(backend)
    state.detail_overrides = {"stopLossPrice": 0}
    await execute(backend, intent)
    state.detail_error = ApiError("read failed", status_code=503)
    result = await backend.refresh_execution_status(intent.intent_id)
    assert result.protection.status == "MISMATCH"
    assert result.next_safe_action == "MANUAL_REVIEW"
    state.detail_error = None
    state.detail_overrides = {"stopLossPrice": None}
    result = await backend.refresh_execution_status(intent.intent_id)
    assert result.protection.status == "UNKNOWN"
    assert result.next_safe_action == "MANUAL_REVIEW"
    restarted = TraderBackend(backend.settings)
    restarted._load_journal()
    restarted._client = client
    backend = restarted
    state.detail_overrides.clear()
    result = await backend.refresh_execution_status(intent.intent_id)
    assert result.state == ExecutionState.EXECUTED
    assert len(writes(client)) == 1


@pytest.mark.parametrize("status", [200, 202])
@pytest.mark.parametrize("body", [b"", b"{}", b"not-json", b'{"netting":true}'])
@pytest.mark.contract_replay
async def test_no_reference_reconciles_original_id_and_protection(sandbox, status, body):
    backend, client, state = sandbox
    intent = await prepare(backend)
    state.response = httpx.Response(status, content=body)
    result = await execute(backend, intent)
    assert result.state == ExecutionState.EXECUTED
    assert result.reference == "42"
    assert result.details["entry_confirmation"] == "MATCHED_ACCOUNT_POSITION"
    assert result.details["submission_status_code"] == status
    assert result.protection.status == "VERIFIED"
    assert len(writes(client)) == 1


@pytest.mark.contract_replay
async def test_202_reference_is_not_final_entry_confirmation(sandbox):
    backend, client, state = sandbox
    intent = await prepare(backend)
    state.response = httpx.Response(202, json={"dealRef": "request-42"})
    state.publish = False
    result = await execute(backend, intent)
    assert result.state == ExecutionState.UNKNOWN
    assert result.reference is None
    assert result.protection.status == "UNKNOWN"
    assert result.details["entry_confirmation"] == "NONE"
    assert not any(call.args[1].endswith("/positionDetail")
                   for call in client._request.await_args_list)
    assert len(writes(client)) == 1


@pytest.mark.parametrize("error", [TimeoutError(), ApiError("transport", status_code=503)])
async def test_ambiguous_write_can_be_confirmed_only_by_readback(sandbox, error):
    backend, client, state = sandbox
    intent = await prepare(backend)
    state.response = error
    result = await execute(backend, intent)
    assert result.state == ExecutionState.EXECUTED
    assert result.reference == "42"
    assert result.protection.status == "VERIFIED"
    assert len(writes(client)) == 1


async def test_backend_rejection_retains_request_without_claiming_protection(sandbox):
    backend, client, state = sandbox
    intent = await prepare(backend)
    state.response = ApiError("invalid protection", status_code=400)
    state.publish = False
    result = await execute(backend, intent)
    assert result.state == ExecutionState.REJECTED
    assert result.reference is None
    assert result.protection.requested == intent.details
    assert result.protection.status == "UNKNOWN"
    assert len(writes(client)) == 1


@pytest.mark.parametrize("status", [404, 429, 503])
async def test_read_failure_retains_known_entry_across_restart(sandbox, status):
    backend, client, state = sandbox
    intent = await prepare(backend)
    state.detail_error = ApiError("private response body", status_code=status)
    result = await execute(backend, intent)
    assert result.state == ExecutionState.UNKNOWN
    assert result.reference == "42"
    assert "private response body" not in result.model_dump_json()
    restarted = TraderBackend(backend.settings)
    restarted._load_journal()
    restarted._client = client
    assert restarted.execution_status(intent.intent_id).reference == "42"
    assert restarted._intents[intent.intent_id].intent.details == intent.details
    state.detail_error = None
    result = await restarted.refresh_execution_status(intent.intent_id)
    assert result.state == ExecutionState.EXECUTED
    assert result.client_order_id == state.submitted["clientOrderId"]
    assert len(writes(client)) == 1


async def test_discovered_reference_survives_subsequent_protection_read_failure(sandbox):
    backend, client, state = sandbox
    intent = await prepare(backend)
    state.response = httpx.Response(202, content=b"")
    calls = [0]
    original = client._request.side_effect

    async def request(method, url, **kwargs):
        if url.endswith("/positionDetail"):
            calls[0] += 1
            if calls[0] == 2:
                raise ApiError("read failed", status_code=503)
        return await original(method, url, **kwargs)

    client._request.side_effect = request
    result = await execute(backend, intent)
    assert result.state == ExecutionState.UNKNOWN
    assert result.reference == "42"
    assert result.last_check_error == "Read-back failed (HTTP 503)."
    assert backend.execution_status(intent.intent_id).reference == "42"
    result = await backend.refresh_execution_status(intent.intent_id)
    assert result.state == ExecutionState.EXECUTED
    assert len(writes(client)) == 1


async def test_protected_entry_cannot_adopt_an_uncorrelated_new_position(sandbox):
    backend, client, state = sandbox
    intent = await prepare(backend)
    state.response = httpx.Response(200, content=b"")
    original = client._request.side_effect

    async def request(method, url, **kwargs):
        response = await original(method, url, **kwargs)
        if method == "POST":
            state.detail.pop("clientOrderId")
            state.positions[0].pop("clientOrderId")
        return response

    client._request.side_effect = request
    result = await execute(backend, intent)
    assert result.state == ExecutionState.UNKNOWN
    assert result.reference is None
    assert result.protection.status == "UNKNOWN"
    assert len(writes(client)) == 1


async def test_reference_and_client_id_cannot_adopt_a_preexisting_position(sandbox):
    backend, client, state = sandbox
    intent = await prepare(backend)
    client_id = backend._intents[intent.intent_id].client_order_id
    existing = {
        "orderNo": 42, "clientOrderId": client_id, "contractCode": "LLG",
        "amount": 10, "buyOrSell": True, **intent.details,
    }
    state.positions = [existing]
    state.orders = {"executedOrders": [existing]}
    state.publish = False
    state.response = httpx.Response(200, json={"netting": True, "dealRef": "42"})
    result = await execute(backend, intent)
    assert result.state == ExecutionState.UNKNOWN
    assert result.reference is None
    assert result.protection.status == "UNKNOWN"
    assert len(writes(client)) == 1
    assert not any(call.args[1].endswith("/positionDetail")
                   for call in client._request.await_args_list)


async def test_binding_change_redacts_protection_and_preserves_original_journal(sandbox):
    backend, client, state = sandbox
    intent = await prepare(backend)
    state.detail_overrides = {"stopLossPrice": None}
    await execute(backend, intent)
    saved = backend._journal_path.read_text()
    backend.settings = replace(backend.settings, api_key="other-key")
    result = await backend.refresh_execution_status(intent.intent_id)
    assert result.state == ExecutionState.UNKNOWN
    assert result.reference is None
    assert result.protection is None
    assert result.next_safe_action == "MANUAL_REVIEW"
    assert backend._journal_path.read_text() == saved
    assert len(writes(client)) == 1


@pytest.mark.parametrize("change", ["binding", "claimed", "foreign-id", "wrong-terms"])
async def test_readback_rechecks_binding_and_position_identity_after_await(sandbox, change):
    backend, client, state = sandbox
    intent = await prepare(backend)
    other = await prepare(backend)
    original = client._request.side_effect

    async def request(method, url, **kwargs):
        if url.endswith("/positionDetail"):
            if change == "binding":
                backend.settings = replace(backend.settings, api_key="other-account-key")
            elif change == "claimed":
                from trader_api_mcp.models import ExecutionResult

                backend._results[other.intent_id] = ExecutionResult(
                    intent_id=other.intent_id, state=ExecutionState.UNKNOWN,
                    operation="market_order", reference="42", message="Already reserved.",
                )
            elif change == "foreign-id":
                state.detail_overrides = {"clientOrderId": "foreign-id"}
            else:
                state.detail_overrides = {"amount": 20}
        return await original(method, url, **kwargs)

    client._request.side_effect = request
    result = await execute(backend, intent)
    assert result.state == ExecutionState.UNKNOWN
    assert result.protection is None or result.protection.status == "UNKNOWN"
    if change == "binding":
        assert result.reference is None
        assert result.next_safe_action == "MANUAL_REVIEW"
        saved = backend._results[intent.intent_id]
        assert saved.reference == "42" and saved.protection.requested == intent.details
    assert len(writes(client)) == 1


async def test_concurrent_calls_for_same_protected_intent_submit_once(sandbox):
    backend, client, _ = sandbox
    intent = await prepare(backend)
    started, release = asyncio.Event(), asyncio.Event()
    original = client._request.side_effect

    async def request(method, url, **kwargs):
        if method == "POST":
            started.set()
            await release.wait()
        return await original(method, url, **kwargs)

    client._request.side_effect = request
    task = asyncio.create_task(execute(backend, intent))
    await started.wait()
    second = await execute(backend, intent)
    assert second.state == ExecutionState.UNKNOWN
    assert second.protection.requested == intent.details
    release.set()
    first = await task
    assert first.state == ExecutionState.EXECUTED
    assert len(writes(client)) == 1


async def test_protected_result_is_an_observation_not_a_continuous_monitor(sandbox):
    backend, client, state = sandbox
    intent = await prepare(backend)
    result = await execute(backend, intent)
    reads = client._request.await_count
    checked = result.protection.checked_at_ms
    state.detail_overrides = {"stopLossPrice": 0}
    cached = await backend.refresh_execution_status(intent.intent_id)
    assert cached == result and cached.protection.checked_at_ms == checked
    assert client._request.await_count == reads


async def test_submission_journal_survives_cancellation_with_protection(sandbox):
    backend, client, _ = sandbox
    intent = await prepare(backend)
    started = asyncio.Event()

    async def blocked_write(*args, **kwargs):
        started.set()
        await asyncio.Event().wait()

    original = client._request.side_effect

    async def request(method, url, **kwargs):
        if method == "POST":
            return await blocked_write()
        return await original(method, url, **kwargs)

    client._request.side_effect = request
    task = asyncio.create_task(execute(backend, intent))
    await started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    restarted = TraderBackend(backend.settings)
    restarted._load_journal()
    result = restarted.execution_status(intent.intent_id)
    assert result.state == ExecutionState.UNKNOWN
    assert result.protection.requested == intent.details
    assert restarted._intents[intent.intent_id].client_order_id == result.client_order_id
    assert len(writes(client)) == 1


@pytest.mark.parametrize("field", ["amount", "take_profit_price", "stop_loss_price",
                                   "take_profit_good_till", "stop_loss_good_till"])
@pytest.mark.parametrize("value", [True, "1"])
async def test_tool_schema_rejects_coerced_prices_and_expiry(sandbox, monkeypatch, field, value):
    backend, client, _ = sandbox
    backend.start = AsyncMock()
    monkeypatch.setattr("trader_api_mcp.server.TraderBackend", lambda _: backend)
    args = {"contract": "LLG", "side": "BUY", "amount": 10, "stop_loss_price": 90,
            "take_profit_price": 110, field: value}
    with pytest.raises(Exception, match="validation error"):
        await create_server(backend.settings).call_tool("prepare_market_order", args)
    assert writes(client) == []
    assert not backend._intents


async def test_tools_round_trip_protection_in_structured_outputs(sandbox, monkeypatch):
    backend, client, _ = sandbox
    backend.start = AsyncMock()
    monkeypatch.setattr("trader_api_mcp.server.TraderBackend", lambda _: backend)
    server = create_server(backend.settings)
    _, intent = await server.call_tool("prepare_market_order", {
        "contract": "LLG", "side": "BUY", "amount": 10, "stop_loss_price": 90,
    })
    assert intent["details"] == {"stopLossPrice": 90, "stopLossGoodTill": 1}
    async def consent(_ctx, _params):
        return ElicitResult(action="accept", content={"approve": True})

    async with create_connected_server_and_client_session(
        server, elicitation_callback=consent,
    ) as session:
        reply = await session.call_tool("execute_market_order", {
            "intent_id": intent["intent_id"], "confirmation_token": intent["confirmation_token"],
            "approved": True,
        })
        assert not reply.isError
        result = reply.structuredContent
    assert result["state"] == "EXECUTED"
    assert result["protection"]["status"] == "VERIFIED"
    assert len(writes(client)) == 1


def test_readback_does_not_interpret_webproxy_expiry_dates_as_policies():
    requested = {"stopLossPrice": 90, "stopLossGoodTill": 1}
    evidence = assess_protection(requested, {
        "stopLossPrice": 90, "stopLossGood": 1, "stopLossGoodTill": "2026-10-15",
    })
    assert evidence.status == "UNKNOWN"
    assert evidence.observed == {"stopLossPrice": 90}


def linked_position_fields():
    return {
        "takeProfitPrice": -1, "stopLossPrice": -1,
        "takeProfitGoodTill": 0, "stopLossGoodTill": 0,
        "takeProfitOrder": {"orderNo": 250, "requestPrice": 110, "goodTill": 0},
        "stopLossOrder": {"orderNo": 251, "requestPrice": 90, "goodTill": 0},
    }


def linked_order(reference, price):
    return {
        "ref": reference, "contract": "LLG", "buyOrSell": False,
        "amount": 10, "requestPrice": price, "good": 1, "goodTill": None,
        "liqList": "42|10.000000,",
    }


async def test_linked_orders_confirm_protection_despite_position_serializer_defaults(sandbox):
    backend, client, state = sandbox
    intent = await prepare(backend)
    state.detail_overrides = linked_position_fields()
    state.order_details = {"250": linked_order(250, 110), "251": linked_order(251, 90)}
    result = await execute(backend, intent)
    assert result.state == ExecutionState.EXECUTED
    assert result.protection.status == "VERIFIED"
    assert result.protection.observed == intent.details
    assert result.details["protection_readback_source"] == "LINKED_WORKING_ORDER_DETAIL"
    assert result.details["protection_order_refs"] == {"takeProfit": "250", "stopLoss": "251"}
    assert result.details["position_protection"]["observed"] == {
        "takeProfitGoodTill": 0, "stopLossGoodTill": 0,
    }
    order_reads = [
        call.kwargs["params"] for call in client._request.await_args_list
        if call.args[1].endswith("/getOrderDetail")
    ]
    assert order_reads == [{"ref": "250", "type": "1"}, {"ref": "251", "type": "1"}]
    assert len(writes(client)) == 1


@pytest.mark.parametrize("change", [
    {"ref": 999}, {"contract": "USDJPY"}, {"buyOrSell": True},
    {"amount": 20}, {"amount": True}, {"liqList": "5960|10.000000,"},
    {"liqList": "42|5.000000,"}, {"liqList": "42|10,5960|10,"},
    {"liqList": "42|nan,"}, {"liqList": "42|10,42|10,"}, {"liqList": None},
])
async def test_unlinked_protection_order_is_not_confirmation(sandbox, change):
    backend, client, state = sandbox
    intent = await prepare(backend)
    state.detail_overrides = linked_position_fields()
    backend.order_detail = AsyncMock(
        side_effect=lambda ref, _: dict(linked_order(250, 110), **change)
        if ref == "250" else linked_order(251, 90),
    )
    result = await execute(backend, intent)
    assert result.state == ExecutionState.UNKNOWN
    assert result.protection.status == "UNKNOWN"
    assert result.reference == "42"
    assert not any(key.startswith("takeProfit") for key in result.protection.observed)
    assert result.details["protection_readback_source"] == "LINKED_WORKING_ORDER_DETAIL"
    assert len(writes(client)) == 1


@pytest.mark.parametrize("change", [{"good": 0}, {"requestPrice": 111}])
async def test_linked_order_actual_terms_mismatch_requires_review(sandbox, change):
    backend, client, state = sandbox
    intent = await prepare(backend)
    state.detail_overrides = linked_position_fields()
    backend.order_detail = AsyncMock(
        side_effect=lambda ref, _: dict(linked_order(250, 110), **change)
        if ref == "250" else linked_order(251, 90),
    )
    result = await execute(backend, intent)
    assert result.state == ExecutionState.UNKNOWN
    assert result.protection.status == "MISMATCH"
    assert result.next_safe_action == "MANUAL_REVIEW"
    assert len(writes(client)) == 1


@pytest.mark.parametrize("prefix", ["takeProfit", "stopLoss"])
@pytest.mark.parametrize(("change", "retained", "status"), [
    ({"good": None}, {"Price": "original"}, "UNKNOWN"),
    ({"good": True}, {"Price": "original"}, "UNKNOWN"),
    ({"good": "1"}, {"Price": "original"}, "UNKNOWN"),
    ({"requestPrice": float("nan")}, {"GoodTill": 1}, "UNKNOWN"),
    ({"requestPrice": 111, "good": None}, {"Price": 111}, "MISMATCH"),
    ({"requestPrice": None, "good": 0}, {"GoodTill": 0}, "MISMATCH"),
])
async def test_linked_terms_retain_valid_evidence_when_another_field_is_missing(
    sandbox, prefix, change, retained, status,
):
    backend, client, state = sandbox
    intent = await prepare(backend)
    state.detail_overrides = linked_position_fields()
    reference, price = ("250", 110) if prefix == "takeProfit" else ("251", 90)
    state.order_details = {"250": linked_order(250, 110), "251": linked_order(251, 90)}
    state.order_details[reference].update(change)
    backend.order_detail = AsyncMock(side_effect=lambda ref, _: state.order_details[ref])
    result = await execute(backend, intent)
    expected = {
        prefix + suffix: price if value == "original" else value
        for suffix, value in retained.items()
    }
    observed = {
        key: value for key, value in result.protection.observed.items()
        if key.startswith(prefix)
    }
    assert observed == expected
    assert result.state == ExecutionState.UNKNOWN
    assert result.protection.status == status
    assert result.next_safe_action == (
        "MANUAL_REVIEW" if status == "MISMATCH" else "CHECK_EXECUTION_STATUS"
    )
    assert len(writes(client)) == 1


@pytest.mark.parametrize("flat_change", [{}, {"takeProfitPrice": 111}, {"stopLossPrice": None}])
async def test_flat_readback_replaces_previous_linked_order_metadata(sandbox, flat_change):
    backend, client, state = sandbox
    intent = await prepare(backend)
    state.detail_overrides = linked_position_fields()
    backend.order_detail = AsyncMock(return_value=None)
    result = await execute(backend, intent)
    assert result.state == ExecutionState.UNKNOWN
    assert result.details["protection_readback_source"] == "LINKED_WORKING_ORDER_DETAIL"
    assert result.details["protection_order_refs"]
    reads_before = backend.order_detail.await_count
    state.detail_overrides = flat_change
    result = await backend.refresh_execution_status(intent.intent_id)
    assert result.details["protection_readback_source"] == "POSITION_DETAIL"
    assert "protection_order_refs" not in result.details
    assert "position_protection" not in result.details
    assert result.details["entry_confirmation"] == "BACKEND_REFERENCE"
    assert result.details["submission_status_code"] == 200
    if flat_change:
        assert result.state == ExecutionState.UNKNOWN
    else:
        assert result.state == ExecutionState.EXECUTED
    reads_after = backend.order_detail.await_count
    assert reads_after == reads_before
    assert len(writes(client)) == 1


async def test_explicit_missing_attachment_cannot_confirm_matching_flat_fields(sandbox):
    backend, client, state = sandbox
    intent = await prepare(backend)
    state.detail_overrides = {"takeProfitOrder": None, "stopLossOrder": None}
    backend.order_detail = AsyncMock()
    result = await execute(backend, intent)
    assert result.state == ExecutionState.UNKNOWN
    assert result.protection.status == "UNKNOWN"
    backend.order_detail.assert_not_awaited()
    assert len(writes(client)) == 1


@pytest.mark.parametrize("side", ["BUY", "SELL"])
@pytest.mark.parametrize("duration", [0, 1, 2])
async def test_linked_order_readback_preserves_both_sides_and_all_expiry_policies(
    sandbox, side, duration,
):
    backend, client, state = sandbox
    tp, sl = (110, 90) if side == "BUY" else (90, 110)
    intent = await backend.prepare_market_order(
        "LLG", 10, side, 120, take_profit_price=tp, stop_loss_price=sl,
        take_profit_good_till=duration, stop_loss_good_till=duration,
    )
    state.detail_overrides = linked_position_fields()
    state.order_details = {
        "250": dict(linked_order(250, tp), good=duration, buyOrSell=side == "SELL"),
        "251": dict(linked_order(251, sl), good=duration, buyOrSell=side == "SELL"),
    }
    result = await execute(backend, intent)
    assert result.state == ExecutionState.EXECUTED
    assert result.protection.observed == intent.details
    assert len(writes(client)) == 1


@pytest.mark.parametrize("field", ["take_profit_price", "stop_loss_price"])
async def test_single_linked_protection_requires_only_requested_order(sandbox, field):
    backend, client, state = sandbox
    prefix, reference, price = (
        ("takeProfit", "250", 110) if field.startswith("take") else ("stopLoss", "251", 90)
    )
    intent = await backend.prepare_market_order("LLG", 10, "BUY", 120, **{field: price})
    state.detail_overrides = linked_position_fields()
    state.order_details = {reference: linked_order(int(reference), price)}
    result = await execute(backend, intent)
    assert result.state == ExecutionState.EXECUTED
    assert result.protection.observed == intent.details
    assert result.details["protection_order_refs"] == {prefix: reference}
    assert len(writes(client)) == 1


@pytest.mark.parametrize("change", [
    {"takeProfitOrder": {"orderNo": 251}}, {"takeProfitOrder": None},
    {"takeProfitOrder": {"orderNo": True}}, {"takeProfitOrder": {"orderNo": ""}},
])
async def test_missing_or_duplicate_attachment_is_not_replaced_with_flat_evidence(sandbox, change):
    backend, client, state = sandbox
    intent = await prepare(backend)
    state.detail_overrides = dict(linked_position_fields(), **change)
    state.order_details = {"250": linked_order(250, 110), "251": linked_order(251, 90)}
    result = await execute(backend, intent)
    assert result.state == ExecutionState.UNKNOWN
    assert result.protection.status == "UNKNOWN"
    assert len(writes(client)) == 1


@pytest.mark.parametrize("error", [None, ApiError("private response", status_code=503)])
async def test_missing_or_failed_working_order_read_preserves_unknown_until_recovery(
    sandbox, error,
):
    backend, client, state = sandbox
    intent = await prepare(backend)
    state.detail_overrides = linked_position_fields()
    backend.order_detail = AsyncMock(return_value=None, side_effect=error)
    result = await execute(backend, intent)
    assert result.state == ExecutionState.UNKNOWN
    assert result.reference == "42"
    assert "private response" not in result.model_dump_json()
    restarted = TraderBackend(backend.settings)
    restarted._load_journal()
    restarted._client = client
    state.order_details = {"250": linked_order(250, 110), "251": linked_order(251, 90)}
    result = await restarted.refresh_execution_status(intent.intent_id)
    assert result.state == ExecutionState.EXECUTED
    assert result.client_order_id == state.submitted["clientOrderId"]
    assert len(writes(client)) == 1


@pytest.mark.parametrize("change", [
    {"orderNo": 99}, {"amount": 5}, {"clientOrderId": 999},
    {"contractCode": "USDJPY"}, {"buyOrSell": False},
    {"takeProfitOrder": {"orderNo": 999}},
])
async def test_position_changed_during_linked_order_reads_cannot_confirm_entry(sandbox, change):
    backend, client, state = sandbox
    intent = await prepare(backend)
    state.detail_overrides = linked_position_fields()

    async def order_detail(ref, _):
        state.detail_overrides.update(change)
        return linked_order(int(ref), 110 if ref == "250" else 90)

    backend.order_detail = AsyncMock(side_effect=order_detail)
    result = await execute(backend, intent)
    assert result.state == ExecutionState.UNKNOWN
    assert result.reference == "42"
    assert result.protection is None or result.protection.status == "UNKNOWN"
    assert len(writes(client)) == 1


async def test_closed_position_during_linked_reads_does_not_claim_verified_protection(sandbox):
    backend, client, state = sandbox
    intent = await prepare(backend)
    state.detail_overrides = linked_position_fields()
    original = client._request.side_effect
    closed = False

    async def order_detail(ref, _):
        nonlocal closed
        closed = True
        return linked_order(int(ref), 110 if ref == "250" else 90)

    async def request(method, url, **kwargs):
        if closed and url.endswith("/positionDetail"):
            raise ApiError("gone", status_code=404)
        return await original(method, url, **kwargs)

    backend.order_detail = AsyncMock(side_effect=order_detail)
    client._request.side_effect = request
    result = await execute(backend, intent)
    assert result.state == ExecutionState.UNKNOWN
    assert result.protection.status == "UNKNOWN"
    assert len(writes(client)) == 1


@pytest.mark.parametrize("change", ["binding", "claimed"])
async def test_linked_order_reads_recheck_account_binding_and_execution_ownership(sandbox, change):
    from trader_api_mcp.models import ExecutionResult

    backend, client, state = sandbox
    intent = await prepare(backend)
    other = await prepare(backend)
    state.detail_overrides = linked_position_fields()

    async def order_detail(ref, _):
        if change == "binding":
            backend.settings = replace(backend.settings, api_key="other-account-key")
        else:
            backend._results[other.intent_id] = ExecutionResult(
                intent_id=other.intent_id, state=ExecutionState.UNKNOWN,
                operation="market_order", reference="42", message="Already reserved.",
            )
        return linked_order(int(ref), 110 if ref == "250" else 90)

    backend.order_detail = AsyncMock(side_effect=order_detail)
    result = await execute(backend, intent)
    assert result.state == ExecutionState.UNKNOWN
    assert result.protection is None or result.protection.status == "UNKNOWN"
    if change == "binding":
        assert result.reference is None
        assert result.next_safe_action == "MANUAL_REVIEW"
        assert backend._results[intent.intent_id].reference == "42"
    assert len(writes(client)) == 1


@pytest.mark.parametrize("value", [float("nan"), float("inf"), -1, 10**1000])
def test_invalid_numeric_readback_is_unverified(value):
    evidence = assess_protection({"stopLossPrice": 90}, {"stopLossPrice": value})
    assert evidence.status == "UNKNOWN"


def test_sell_protection_uses_opposite_boundaries():
    with pytest.raises(ValueError, match="below bid"):
        market_protection_fields("SELL", quote(), 110, None, None, None)
    with pytest.raises(ValueError, match="above ask"):
        market_protection_fields("SELL", quote(), None, None, 90, None)


@pytest.fixture
async def auth_dispatch(sandbox):
    backend, client, state = sandbox
    routes = client._request
    original_auth = client._auth_headers
    state.sent_bodies = []
    state.sent_headers = []
    state.auth_change = lambda: None
    state.reject_first = False
    state.reject_all = False
    state.write_status = None
    state.refresh_status = None
    state.auth_calls = 0

    async def auth_headers():
        state.auth_calls += 1
        if state.auth_calls == 2 and not state.reject_first:
            state.auth_change()
        return await original_auth()

    async def transport(request):
        if request.url.path.endswith("/tokens/auth"):
            state.auth_change()
            if state.refresh_status is not None:
                return httpx.Response(state.refresh_status)
            return httpx.Response(200, json={"access_token": "test-refreshed"})
        if request.method == "POST":
            state.sent_bodies.append(json.loads(request.content))
            state.sent_headers.append(request.headers["Authorization"])
            if state.write_status is not None:
                return httpx.Response(state.write_status)
            if state.reject_all or (state.reject_first and len(state.sent_bodies) == 1):
                return httpx.Response(401)
        kwargs = {"headers": {"Authorization": "Bearer test-access"}}
        if request.method == "POST":
            kwargs["json"] = json.loads(request.content)
        else:
            kwargs["params"] = dict(request.url.params)
        return await routes(request.method, str(request.url).split("?")[0], **kwargs)

    await client._http.aclose()
    client._http = httpx.AsyncClient(transport=httpx.MockTransport(transport))
    client._access_token = "test-access"
    client._request = TraderApiClient._request.__get__(client)
    client._auth_headers = AsyncMock(side_effect=auth_headers)
    return backend, client, state


@pytest.mark.parametrize("stage", ["authentication", "401-refresh"])
@pytest.mark.parametrize("change", ["expired", "disabled", "binding", "terms"])
async def test_authentication_cannot_bypass_submission_guard(
    auth_dispatch, stage, change, monkeypatch,
):
    backend, client, state = auth_dispatch
    intent = await prepare(backend)
    settings = backend.settings
    original_intent = backend._intents[intent.intent_id].intent.model_copy(deep=True)
    state.reject_first = stage == "401-refresh"

    def change_guard():
        if change == "expired":
            monkeypatch.setattr("trader_api_mcp.backend.time.time", lambda: intent.expires_at + 1)
        elif change == "disabled":
            backend.settings = replace(settings, enable_trading=False)
        elif change == "binding":
            backend.settings = replace(settings, api_key="other-key")
        else:
            backend._intents[intent.intent_id].intent.details["stopLossPrice"] = 80

    state.auth_change = change_guard
    result = await execute(backend, intent)
    assert result.state == ExecutionState.REJECTED
    assert result.confirmation_evidence == "LOCAL_GUARD_REJECTION"
    assert result.reference is None
    assert result.protection.status == "UNKNOWN"
    assert result.protection.requested == original_intent.details
    assert len(state.sent_bodies) == (1 if state.reject_first else 0)
    assert state.detail is None
    saved = json.loads(backend._journal_path.read_text())["results"][intent.intent_id]
    assert saved["state"] == "REJECTED"
    assert saved["confirmation_evidence"] == "LOCAL_GUARD_REJECTION"
    backend.settings = settings
    backend._intents[intent.intent_id].intent = original_intent
    assert await execute(backend, intent) == result
    assert len(state.sent_bodies) == (1 if state.reject_first else 0)


async def test_valid_401_refresh_keeps_the_exact_protected_request(auth_dispatch):
    backend, client, state = auth_dispatch
    intent = await prepare(backend)
    state.reject_first = True
    result = await execute(backend, intent)
    assert result.state == ExecutionState.EXECUTED
    assert result.protection.status == "VERIFIED"
    assert len(state.sent_bodies) == 2
    assert state.sent_bodies[0] == state.sent_bodies[1] == state.submitted
    assert state.sent_bodies[0]["clientOrderId"] == result.client_order_id
    assert state.sent_headers == ["Bearer test-access", "Bearer test-refreshed"]


@pytest.mark.parametrize("stage", ["authentication", "401-refresh"])
@pytest.mark.parametrize("change", ["stale", "take-profit-crossed", "stop-loss-crossed",
                                   "foreign-contract", "unavailable", "read-failure"])
async def test_dispatch_rechecks_quote_after_authentication(auth_dispatch, stage, change):
    backend, client, state = auth_dispatch
    intent = await prepare(backend)
    state.reject_first = stage == "401-refresh"

    def change_quote():
        if change == "unavailable":
            backend.latest_quote.side_effect = TimeoutError("private transport details")
        elif change == "read-failure":
            backend.latest_quote.side_effect = ApiError(
                "private transport details", status_code=503,
            )
        else:
            changes = {
                "stale": {"freshness": Freshness(status="STALE")},
                "take-profit-crossed": {"bid": 110, "ask": 110.5},
                "stop-loss-crossed": {"bid": 89, "ask": 89.5},
                "foreign-contract": {"contract": "USDJPY"},
            }
            backend.latest_quote.return_value = quote(**changes[change])

    state.auth_change = change_quote
    result = await execute(backend, intent)
    assert result.state == ExecutionState.REJECTED
    assert result.confirmation_evidence == "LOCAL_GUARD_REJECTION"
    assert result.reference is None and state.detail is None
    assert result.protection.requested == intent.details
    assert "private transport details" not in result.model_dump_json()
    assert len(state.sent_bodies) == (1 if state.reject_first else 0)
    saved = json.loads(backend._journal_path.read_text())["results"][intent.intent_id]
    assert saved["confirmation_evidence"] == "LOCAL_GUARD_REJECTION"
    backend.latest_quote.side_effect = None
    backend.latest_quote.return_value = quote()
    assert await execute(backend, intent) == result
    assert len(state.sent_bodies) == (1 if state.reject_first else 0)


@pytest.mark.parametrize("stage", ["authentication", "401-refresh"])
async def test_dispatch_uses_current_receive_age_not_the_previous_fresh_label(
    auth_dispatch, stage,
):
    backend, client, state = auth_dispatch
    clock = [0.0]
    session = ObservedPriceSession(backend.settings, clock=lambda: clock[0])
    session._client = SimpleNamespace(get_price_info=lambda _: SimpleNamespace(
        bid=100, ask=100.5, tag="quote-tag",
    ))
    session._price_listener_id = "listener"
    session._record_price_update(SimpleNamespace(contract_codes=["LLG"]))
    backend._price_session = session
    backend.latest_quote = TraderBackend.latest_quote.__get__(backend)
    intent = await prepare(backend)
    state.reject_first = stage == "401-refresh"
    state.auth_change = lambda: clock.__setitem__(0, 40.0)
    result = await execute(backend, intent)
    assert result.state == ExecutionState.REJECTED
    assert result.confirmation_evidence == "LOCAL_GUARD_REJECTION"
    assert session.quote_freshness("LLG", 30).status == "STALE"
    assert len(state.sent_bodies) == (1 if state.reject_first else 0)
    assert state.detail is None
    await session.close()


@pytest.mark.parametrize("stage", ["authentication", "401-refresh"])
@pytest.mark.parametrize("change", ["expired", "disabled", "binding", "terms"])
async def test_final_quote_read_cannot_bypass_approval_guard(
    auth_dispatch, stage, change, monkeypatch,
):
    backend, client, state = auth_dispatch
    intent = await prepare(backend)
    settings = backend.settings
    state.reject_first = stage == "401-refresh"
    calls = 0

    async def read_quote(_):
        nonlocal calls
        calls += 1
        if calls == (4 if state.reject_first else 2):
            if change == "expired":
                monkeypatch.setattr(
                    "trader_api_mcp.backend.time.time", lambda: intent.expires_at + 1,
                )
            elif change == "disabled":
                backend.settings = replace(settings, enable_trading=False)
            elif change == "binding":
                backend.settings = replace(settings, api_key="other-key")
            else:
                backend._intents[intent.intent_id].intent.details["stopLossPrice"] = 80
        return quote()

    backend.latest_quote.side_effect = read_quote
    result = await execute(backend, intent)
    assert result.state == ExecutionState.REJECTED
    assert result.confirmation_evidence == "LOCAL_GUARD_REJECTION"
    assert len(state.sent_bodies) == (1 if state.reject_first else 0)
    assert state.detail is None
    assert result.protection.requested == intent.details


async def test_a_second_401_does_not_start_an_unbounded_mutation_retry(auth_dispatch):
    backend, client, state = auth_dispatch
    intent = await prepare(backend)
    state.reject_first = state.reject_all = True
    result = await execute(backend, intent)
    assert result.state == ExecutionState.REJECTED
    assert result.confirmation_evidence == "API_REJECTION"
    assert len(state.sent_bodies) == 2
    assert state.sent_bodies[0] == state.sent_bodies[1]
    assert state.detail is None


@pytest.mark.parametrize("status", [408, 409, 429, 503])
async def test_non_401_ambiguity_never_retries_the_protected_submission(auth_dispatch, status):
    backend, client, state = auth_dispatch
    intent = await prepare(backend)
    state.write_status = status
    result = await execute(backend, intent)
    assert result.state == ExecutionState.UNKNOWN
    assert len(state.sent_bodies) == 1
    assert result.client_order_id == state.sent_bodies[0]["clientOrderId"]
    assert await execute(backend, intent) == result
    assert len(state.sent_bodies) == 1


async def test_failed_token_refresh_does_not_repeat_the_protected_trade(
    auth_dispatch, monkeypatch,
):
    monkeypatch.setattr("trader_api_mcp.trader_client.TOKEN_EXCHANGE_RETRY_DELAY_SECONDS", 0)
    backend, client, state = auth_dispatch
    intent = await prepare(backend)
    state.reject_first = True
    state.refresh_status = 503
    result = await execute(backend, intent)
    assert result.state == ExecutionState.UNKNOWN
    assert len(state.sent_bodies) == 1
    assert result.client_order_id == state.sent_bodies[0]["clientOrderId"]
    assert state.detail is None
