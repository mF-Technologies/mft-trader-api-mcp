import asyncio
import copy
import json
import time
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from mcp.shared.memory import create_connected_server_and_client_session
from mcp.types import ElicitResult

from trader_api_mcp.approval import approval_signature, mutation_request
from trader_api_mcp.backend import TraderBackend
from trader_api_mcp.chat import approval_text
from trader_api_mcp.config import Settings
from trader_api_mcp.models import ExecutionState, Freshness, Quote
from trader_api_mcp.pending_orders import matches_pending_order, read_order_state
from trader_api_mcp.server import create_server
from trader_api_mcp.trader_client import ApiError, TraderApiClient


@pytest.fixture
async def sandbox(tmp_path, monkeypatch):
    monkeypatch.setattr("trader_api_mcp.reconciliation.RETRY_DELAY_SECONDS", 0)
    settings = Settings(
        environment="demo", api_key="synthetic-key", username="synthetic-user", trade_key="test",
        web_proxy_url="https://wp.invalid", fxserver_rest_url="https://fx.invalid",
        fxserver_ws_url="wss://fx.invalid", price_agent_ws_url="wss://pa.invalid",
        chart_server_url="https://chart.invalid", enable_trading=True, require_confirmation=True,
        journal_path=str(tmp_path / "journal.json"),
    )
    backend = TraderBackend(settings)
    client = TraderApiClient(web_proxy_url=settings.web_proxy_url,
                             fxserver_url=settings.fxserver_rest_url,
                             chart_server_url=settings.chart_server_url, api_key=settings.api_key)
    backend._client = client
    backend.contract_settings = AsyncMock(return_value=[{
        "market": "USDJPY", "contractSize": 100000, "minTradeLot": 0.1,
        "minLotIncrementUnit": 0.1, "maxOrderLot": 10, "enabled": True,
    }])
    backend.latest_quote = AsyncMock(return_value=Quote(
        contract="USDJPY", bid=150, ask=150.01, price_tag_present=True,
        freshness=Freshness(status="FRESH"),
    ))
    state = SimpleNamespace(
        working={"42": working()}, executed={}, cancelled={}, writes=[],
        status=200, body=None, error=None, publish=True, snapshot_error=None,
    )

    async def request(method, url, **kwargs):
        if method == "GET":
            if state.snapshot_error:
                raise state.snapshot_error
            if url.endswith("/getOrderToday"):
                return httpx.Response(200, json={
                    "workingOrders": list(state.working.values()),
                    "executedOrders": list(state.executed.values()),
                    "cancelledOrders": list(state.cancelled.values()),
                })
            assert url.endswith("/getOrderDetail")
            group = {"1": state.working, "2": state.executed, "3": state.cancelled}[
                kwargs["params"]["type"]
            ]
            return httpx.Response(200, json=group.get(kwargs["params"]["ref"]))
        body = dict(kwargs["json"])
        state.writes.append((url, body))
        if state.error:
            raise state.error
        if state.publish:
            if url.endswith("/editOrder"):
                record = state.working[body["orderNo"]]
                for key, value in body.items():
                    alias = {"price": "requestPrice", "goodTill": "good",
                             "takeProfitGoodTill": "takeProfitGood",
                             "stopLossGoodTill": "stopLossGood"}.get(key, key)
                    if key != "orderNo":
                        record[alias] = value
            elif url.endswith("/cancelOrder"):
                state.cancelled[body["orderNo"]] = state.working.pop(body["orderNo"])
            else:
                assert url.endswith("/addOrder")
                state.working["43"] = dict(
                    working(ref=43), contract=body["contractCode"], buyOrSell=body["buyOrSell"],
                    amount=body["amount"], requestPrice=body["price"],
                    limitOrStop=not body["limitOrStop"], good=body["goodTill"],
                    clientOrderId=body["clientOrderId"],
                )
                for prefix in ("takeProfit", "stopLoss"):
                    state.working["43"][prefix + "Price"] = body.get(prefix + "Price", 0)
                    state.working["43"][prefix + "Good"] = body.get(prefix + "GoodTill", 1)
        payload = state.body
        if payload is None:
            if url.endswith("/cancelOrder"):
                return httpx.Response(state.status)
            payload = {"orderNo": "43" if url.endswith("/addOrder") else body["orderNo"]}
        return httpx.Response(state.status, json=payload)

    client._auth_headers = AsyncMock(return_value={})
    client._request = AsyncMock(side_effect=request)
    try:
        yield backend, client, state
    finally:
        await client.__aexit__(None, None, None)


def working(**changes):
    return dict({
        "ref": 42, "contract": "USDJPY", "buyOrSell": True, "amount": 10000,
        "clientOrderId": 123, "requestPrice": 149, "limitOrStop": False, "good": 1,
        "takeProfitPrice": 152, "takeProfitGood": 1, "stopLossPrice": 148,
        "stopLossGood": 1, "createDate": "2026-10-17T00:00:00+08:00",
    }, **changes)


async def edit(backend, **changes):
    values = dict(order_ref="42", price=149.5, amount=None, good_till=None,
                  take_profit_price=None, take_profit_good_till=None, stop_loss_price=None,
                  stop_loss_good_till=None, ttl_seconds=300)
    values.update(changes)
    return await backend.prepare_edit_order(**values)


async def cancel(backend):
    return await backend.prepare_cancel_order("42", "User requested cancellation", 300)


async def execute(backend, intent, approved=True):
    return await getattr(backend, "execute_" + intent.operation)(
        intent.intent_id, intent.confirmation_token, approved,
    )


@pytest.mark.parametrize("accept", [True, False])
async def test_cancel_pending_order_forms_use_existing_local_reference(
    sandbox, monkeypatch, accept,
):
    backend, _, state = sandbox
    backend.start = AsyncMock()
    backend.close = AsyncMock()
    monkeypatch.setattr("trader_api_mcp.server.TraderBackend", lambda _: backend)
    forms = []

    async def elicit(_ctx, params):
        forms.append(json.loads(params.message.split("```json\n")[1].split("\n```")[0]))
        return ElicitResult(action="accept", content={"approve": True}) if accept else (
            ElicitResult(action="decline")
        )

    async with create_connected_server_and_client_session(
        create_server(backend.settings), elicitation_callback=elicit,
    ) as session:
        preview = await session.call_tool("cancel_pending_order", {"request": {
            "action": "preview", "order_ref": "42", "comment": "Requested by user",
        }})
        assert not preview.isError, preview.content
        terms = preview.structuredContent["result"]
        assert terms["prior_order"]["order_ref"] == "42"
        assert {"client_order_id", "confirmation_token"}.isdisjoint(terms)
        assert not state.writes and not forms
        request = {"request": {"action": "submit", "intent_id": terms["intent_id"]}}
        bad = {"request": {**request["request"], "order_ref": "99"}}
        assert (await session.call_tool("cancel_pending_order", bad)).isError
        result = await session.call_tool("cancel_pending_order", request)
        assert result.isError is not accept
        assert (await session.call_tool("cancel_pending_order", request)).isError
        outcome = await session.call_tool("get_execution_status", {"intent_id": terms["intent_id"]})
        status = outcome.structuredContent["result"]
        if accept:
            assert status["state"] == "EXECUTED"
        else:
            assert status is None
    [form] = forms
    assert form["details"] == {"orderNo": "42", "comment": "Requested by user"}
    if accept:
        [(url, body)] = state.writes
        assert url.endswith("/cancelOrder") and body == form["details"]
        assert status["confirmation_evidence"] == "BACKEND_REFERENCE"
    else:
        assert not state.writes


@pytest.mark.parametrize("outcome", ["accepted", "declined", "changed", "delayed"])
async def test_edit_pending_order_uses_one_approved_mutation_id(sandbox, monkeypatch, outcome):
    backend, client, state = sandbox
    backend.start = AsyncMock()
    backend.close = AsyncMock()
    monkeypatch.setattr("trader_api_mcp.server.TraderBackend", lambda _: backend)
    forms = []

    async def elicit(_ctx, params):
        forms.append(json.loads(params.message.split("```json\n")[1].split("\n```")[0]))
        if outcome == "declined":
            return ElicitResult(action="decline")
        if outcome == "changed":
            state.working["42"]["requestPrice"] = 149.25
        return ElicitResult(action="accept", content={"approve": True})

    if outcome == "delayed":
        state.status, state.publish = 202, False
    async with create_connected_server_and_client_session(
        create_server(backend.settings), elicitation_callback=elicit,
    ) as session:
        no_changes = await session.call_tool("edit_pending_order", {
            "request": {"action": "preview", "order_ref": "42"},
        })
        assert no_changes.isError
        preview = await session.call_tool("edit_pending_order", {
            "request": {"action": "preview", "order_ref": "42", "price": 149.5},
        })
        assert not preview.isError, preview.content
        terms = preview.structuredContent["result"]
        edit_id = terms["client_order_id"]
        assert terms["prior_order"]["order_ref"] == "42"
        original_id = terms["prior_order"]["client_order_id"]
        assert original_id == "123"
        assert terms["prior_order"]["terms"]["price"] == 149
        assert terms["changes"] == {"price": 149.5}
        assert {"intent_id", "confirmation_token"}.isdisjoint(terms)
        assert not state.writes
        submit = {"request": {"action": "submit", "client_order_id": edit_id}}
        assert (await session.call_tool("submit_pending_order", submit)).isError
        assert (await session.call_tool("edit_pending_order", {
            "request": {**submit["request"], "price": 149.75},
        })).isError
        assert not forms
        response = await session.call_tool("edit_pending_order", submit)
        assert response.isError == (outcome in {"declined", "changed"})
        if not response.isError:
            result = response.structuredContent["result"]
            assert result["client_order_id"] == edit_id
            assert result["state"] == ("UNKNOWN" if outcome == "delayed" else "EXECUTED")
            assert "intent_id" not in result
            assert (await session.call_tool("edit_pending_order", submit)).isError
        if outcome in {"accepted", "delayed"}:
            [(url, body)] = state.writes
            assert url.endswith("/editOrder")
            assert body == {"orderNo": "42", "price": 149.5, "clientOrderId": edit_id}
            assert state.working["42"]["takeProfitPrice"] == 152
            assert state.working["42"]["stopLossPrice"] == 148
        else:
            assert not state.writes
    [form] = forms
    assert form["client_order_id"] == edit_id
    assert form["prior_order"] == terms["prior_order"]
    assert form["details"] == {"orderNo": "42", "price": 149.5}
    assert {"intent_id", "confirmation_token"}.isdisjoint(form)
    if outcome == "delayed":
        restarted = TraderBackend(backend.settings)
        restarted._client = client
        restarted._load_journal()
        state.working["42"]["requestPrice"] = 149.5
        uncorrelated = await restarted.refresh_client_order_status(edit_id)
        assert uncorrelated.state == ExecutionState.UNKNOWN
        state.working["42"]["clientOrderId"] = edit_id
        recovered = await restarted.refresh_client_order_status(edit_id)
        assert recovered.state == ExecutionState.EXECUTED and recovered.reference == "42"
        assert len(state.writes) == 1


@pytest.mark.parametrize("webproxy_stop", [False, True])
def test_order_type_is_normalized_without_changing_raw_readback(webproxy_stop):
    raw = working(limitOrStop=webproxy_stop)
    state = read_order_state(raw)
    assert state.terms["limitOrStop"] is not webproxy_stop
    assert raw["limitOrStop"] is webproxy_stop


@pytest.mark.parametrize("reported_type", [None, 0, 1, "false", "true", {}])
def test_order_type_must_be_a_reported_boolean(reported_type):
    with pytest.raises(ValueError, match="boolean"):
        read_order_state(working(limitOrStop=reported_type))


def test_unset_protection_sentinels_are_normalized():
    state = read_order_state(working(
        takeProfitPrice=0, takeProfitGood=-1,
        stopLossPrice=0, stopLossGood=-1,
    ))
    assert state.terms["takeProfitPrice"] == 0
    assert state.terms["takeProfitGoodTill"] is None
    assert state.terms["stopLossPrice"] == 0
    assert state.terms["stopLossGoodTill"] is None


@pytest.mark.parametrize("prepare", [edit, cancel])
async def test_orders_without_protection_can_be_prepared_for_edit_or_cancel(sandbox, prepare):
    backend, _, state = sandbox
    state.working["42"].update(
        takeProfitPrice=0, takeProfitGood=-1,
        stopLossPrice=0, stopLossGood=-1,
    )
    intent = await prepare(backend)
    assert intent.prior_order.terms["takeProfitGoodTill"] is None
    assert intent.prior_order.terms["stopLossGoodTill"] is None
    assert not state.writes


@pytest.mark.parametrize(("side", "kind", "price"), [
    ("BUY", "LIMIT", 149), ("BUY", "STOP", 151),
    ("SELL", "LIMIT", 151), ("SELL", "STOP", 149),
])
@pytest.mark.parametrize("edit_expiry_only", [False, True])
@pytest.mark.contract_replay
async def test_full_protected_lifecycle_preserves_unrelated_order(
    sandbox, side, kind, price, edit_expiry_only,
):
    backend, _, state = sandbox
    original = copy.deepcopy(state.working["42"])
    above = side == "BUY"
    intent = await backend.prepare_pending_order(
        "USDJPY", 10000, side, kind, price, 2,
        take_profit_price=price + (2 if above else -2), take_profit_good_till=1,
        stop_loss_price=price + (-2 if above else 2), stop_loss_good_till=0,
    )
    result = await execute(backend, intent)
    assert result.state is ExecutionState.EXECUTED and result.reference == "43"
    assert result.details["order_status"] == "WORKING"
    assert state.working["43"]["limitOrStop"] is (kind == "STOP")
    assert state.writes[0][1]["limitOrStop"] is (kind == "LIMIT")
    changed = await edit(
        backend, order_ref="43",
        price=None if edit_expiry_only else price + (0.1 if above else -0.1),
        good_till=1 if edit_expiry_only else None,
    )
    assert changed.contract == "USDJPY" and changed.amount == 10000
    assert changed.prior_order.terms["limitOrStop"] is (kind == "LIMIT")
    assert changed.prior_order.terms["takeProfitGoodTill"] == 1
    result = await execute(backend, changed)
    assert result.state is ExecutionState.EXECUTED and result.reconciled
    cancelled = await backend.prepare_cancel_order("43", "QA cleanup", 300)
    result = await execute(backend, cancelled)
    assert result.state is ExecutionState.EXECUTED
    assert result.confirmation_evidence == "BACKEND_REFERENCE"
    assert state.working == {"42": original}
    assert list(state.cancelled) == ["43"]
    assert len(state.writes) == 3


@pytest.mark.parametrize(("policy", "expiry"), [
    (1, None), (0, "2026-10-23T00:00:00+08:00"), (2, "2026-10-19T00:00:00+08:00"),
])
async def test_creation_reads_policy_from_good_without_confusing_expiry_date(
    sandbox, policy, expiry,
):
    backend, _, state = sandbox
    intent = await backend.prepare_pending_order(
        "USDJPY", 10000, "BUY", "LIMIT", 149, policy,
        take_profit_price=152, take_profit_good_till=policy,
        stop_loss_price=148, stop_loss_good_till=policy,
    )
    state.publish = False
    state.working["43"] = working(
        ref=43, requestPrice=149, good=policy, goodTill=expiry,
        takeProfitGood=policy, takeProfitGoodTill=expiry,
        stopLossGood=policy, stopLossGoodTill=expiry,
        clientOrderId=backend._intents[intent.intent_id].client_order_id,
    )

    result = await execute(backend, intent)

    assert result.state is ExecutionState.EXECUTED
    assert result.reference == "43"
    assert result.confirmation_evidence == "MATCHED_PENDING_ORDER"
    assert len(state.writes) == 1
    wrong_policy = dict(state.working["43"], good=(policy + 1) % 3)
    assert not matches_pending_order(wrong_policy, intent)


@pytest.mark.parametrize(("side", "kind", "price"), [
    ("BUY", "LIMIT", 149), ("BUY", "STOP", 151),
    ("SELL", "LIMIT", 151), ("SELL", "STOP", 149),
])
async def test_wrong_webproxy_type_stays_unknown_until_original_readback_matches(
    sandbox, side, kind, price,
):
    backend, _, state = sandbox
    intent = await backend.prepare_pending_order("USDJPY", 10000, side, kind, price)
    state.publish = False
    state.working["43"] = working(
        ref=43, buyOrSell=side == "BUY", requestPrice=price,
        limitOrStop=kind == "LIMIT",
        clientOrderId=backend._intents[intent.intent_id].client_order_id,
    )
    result = await execute(backend, intent)
    assert result.state is ExecutionState.UNKNOWN
    assert len(state.writes) == 1
    state.working["43"]["limitOrStop"] = kind == "STOP"
    result = await backend.refresh_execution_status(intent.intent_id)
    assert result.state is ExecutionState.EXECUTED and result.reference == "43"
    assert len(state.writes) == 1


@pytest.mark.parametrize("prepare", [edit, cancel])
async def test_preparation_binds_original_full_terms_and_does_not_write(sandbox, prepare):
    backend, _, state = sandbox
    intent = await prepare(backend)
    assert not state.writes
    assert intent.prior_order == read_order_state(state.working["42"])
    assert intent.contract == "USDJPY" and intent.side == "BUY" and intent.amount == 10000
    card = approval_text(intent.model_dump(mode="json"), "en")
    assert "Prior order" in card and "149" in card and "152" in card and "148" in card
    pending = backend._intents[intent.intent_id]
    pending.intent.prior_order.terms["price"] = 130
    with pytest.raises(PermissionError):
        await execute(backend, intent)
    assert not state.writes


@pytest.mark.parametrize("prepare", [edit, cancel])
@pytest.mark.parametrize("change", [
    {"amount": 20000}, {"contract": "EURUSD"}, {"buyOrSell": False},
    {"requestPrice": 148.5}, {"good": 2}, {"clientOrderId": 999},
    {"takeProfitGood": 0}, {"stopLossPrice": 147}, {"limitOrStop": True},
])
async def test_changed_original_order_cannot_execute_stale_approval(sandbox, prepare, change):
    backend, _, state = sandbox
    intent = await prepare(backend)
    state.working["42"].update(change)
    with pytest.raises(ValueError, match="changed"):
        await execute(backend, intent)
    assert not state.writes


@pytest.mark.parametrize("prepare", [edit, cancel])
@pytest.mark.parametrize("bucket", ["executed", "cancelled", "missing"])
async def test_filled_cancelled_or_missing_order_never_mutates(sandbox, prepare, bucket):
    backend, _, state = sandbox
    intent = await prepare(backend)
    record = state.working.pop("42")
    if bucket != "missing":
        getattr(state, bucket)["42"] = record
    with pytest.raises(ValueError, match="working"):
        await execute(backend, intent)
    assert not state.writes


@pytest.mark.parametrize("prepare", [edit, cancel])
async def test_concurrent_submissions_dispatch_once(sandbox, prepare):
    backend, _, state = sandbox
    intent = await prepare(backend)
    results = await asyncio.gather(execute(backend, intent), execute(backend, intent))
    assert all(result.state in {ExecutionState.UNKNOWN, ExecutionState.EXECUTED}
               for result in results)
    assert len(state.writes) == 1


@pytest.mark.parametrize("changes", [
    {"price": True}, {"amount": True}, {"good_till": True}, {"good_till": 1.0},
    {"amount": 15000}, {"amount": 2000000}, {"price": 151},
    {"take_profit_price": 149}, {"stop_loss_price": 150},
    {"take_profit_good_till": False}, {"stop_loss_price": 0},
])
async def test_edit_rejects_invalid_combined_terms_without_writing(sandbox, changes):
    backend, _, state = sandbox
    with pytest.raises(ValueError):
        await edit(backend, **changes)
    assert not backend._intents and not state.writes


@pytest.mark.parametrize("prepare", [edit, cancel])
async def test_denial_and_expiry_submit_nothing(sandbox, prepare):
    backend, _, state = sandbox
    intent = await prepare(backend)
    with pytest.raises(PermissionError):
        await execute(backend, intent, False)
    pending = backend._intents[intent.intent_id]
    pending.intent.expires_at = time.time() - 1
    backend._bind_pending(pending)
    with pytest.raises(ValueError, match="expired"):
        await execute(backend, pending.intent)
    assert not state.writes


@pytest.mark.contract_replay
async def test_wrong_or_202_edit_receipt_alone_cannot_confirm_manual_matching_terms(sandbox):
    backend, _, state = sandbox
    intent = await edit(backend)
    state.status, state.body, state.publish = 202, {"orderNo": "42"}, False
    result = await execute(backend, intent)
    assert result.state is ExecutionState.UNKNOWN
    state.working["42"]["requestPrice"] = 149.5
    result = await backend.refresh_execution_status(intent.intent_id)
    assert result.state is ExecutionState.UNKNOWN
    assert len(state.writes) == 1
    state.working["42"]["clientOrderId"] = result.client_order_id
    result = await backend.refresh_execution_status(intent.intent_id)
    assert result.state is ExecutionState.EXECUTED


@pytest.mark.parametrize("status,body", [(200, {"orderNo": "foreign"}), (200, {}), (202, {})])
@pytest.mark.contract_replay
async def test_edit_requires_correlated_readback_even_with_a_reference(sandbox, status, body):
    backend, _, state = sandbox
    intent = await edit(backend)
    state.status, state.body, state.publish = status, body, False
    result = await execute(backend, intent)
    assert result.state is ExecutionState.UNKNOWN and len(state.writes) == 1
    assert result.confirmation_evidence == "NONE"


async def test_edit_receipt_requires_all_requested_and_preserved_terms(sandbox):
    backend, _, state = sandbox
    intent = await edit(backend)
    state.publish = False
    result = await execute(backend, intent)
    assert result.state is ExecutionState.UNKNOWN
    state.working["42"]["requestPrice"] = 149.5
    state.working["42"]["stopLossGood"] = 2
    checked = await backend.refresh_execution_status(intent.intent_id)
    assert checked.state is ExecutionState.UNKNOWN
    state.working["42"]["stopLossGood"] = 1
    checked = await backend.refresh_execution_status(intent.intent_id)
    assert checked.state is ExecutionState.EXECUTED


@pytest.mark.parametrize("prepare", [edit, cancel])
@pytest.mark.parametrize("failure", [ApiError("gateway", status_code=500), TimeoutError(),
                                     ApiError("duplicate", status_code=409)])
@pytest.mark.contract_replay
async def test_unknown_restart_keeps_original_request_and_never_reposts(sandbox, prepare, failure):
    backend, client, state = sandbox
    intent = await prepare(backend)
    state.error = failure
    result = await execute(backend, intent)
    assert result.state is ExecutionState.UNKNOWN
    assert result.details["submission_status_code"] == getattr(failure, "status_code", None)
    restarted = TraderBackend(backend.settings)
    restarted._load_journal()
    restarted._client = client
    state.error = None
    if intent.operation == "edit_order":
        state.working["42"].update(requestPrice=149.5, clientOrderId=result.client_order_id)
    else:
        state.cancelled["42"] = state.working.pop("42")
    result = await restarted.refresh_execution_status(intent.intent_id)
    assert result.state is ExecutionState.EXECUTED
    assert len(state.writes) == 1
    assert await execute(restarted, intent) == result
    assert len(state.writes) == 1


async def test_pending_mutations_are_blocked_by_an_unknown_original_edit(sandbox):
    backend, _, state = sandbox
    intent = await edit(backend)
    state.publish = False
    await execute(backend, intent)
    with pytest.raises(ValueError, match="unresolved"):
        await cancel(backend)
    with pytest.raises(ValueError, match="unresolved"):
        await edit(backend)
    assert len(state.writes) == 1


@pytest.mark.contract_replay
async def test_cancel_conflicting_working_and_cancelled_records_remains_unknown(sandbox):
    backend, _, state = sandbox
    intent = await cancel(backend)
    state.publish = False
    state.status = 202
    submitted = await execute(backend, intent)
    assert submitted.state is ExecutionState.UNKNOWN
    state.cancelled["42"] = copy.deepcopy(state.working["42"])
    result = await backend.refresh_execution_status(intent.intent_id)
    assert result.state is ExecutionState.UNKNOWN and result.last_check_error
    assert len(state.writes) == 1


@pytest.mark.parametrize("prepare", [edit, cancel])
async def test_state_change_during_auth_is_rejected_before_dispatch(sandbox, prepare):
    backend, client, state = sandbox
    intent = await prepare(backend)
    client._auth_headers.reset_mock()

    async def authentication():
        if client._auth_headers.await_count == 3:
            state.working["42"]["amount"] = 20000
        return {}

    client._auth_headers.side_effect = authentication
    result = await execute(backend, intent)
    assert result.state is ExecutionState.REJECTED
    assert result.confirmation_evidence == "LOCAL_GUARD_REJECTION"
    assert not state.writes


async def test_changed_account_after_auth_cannot_submit(sandbox):
    backend, client, state = sandbox
    intent = await edit(backend)
    client._auth_headers.reset_mock()

    async def authentication():
        if client._auth_headers.await_count == 3:
            backend.settings = replace(backend.settings, username="other")
        return {}

    client._auth_headers.side_effect = authentication
    result = await execute(backend, intent)
    assert result.state is ExecutionState.REJECTED and not state.writes


async def test_refresh_after_401_cannot_bypass_changed_original_terms(sandbox):
    backend, client, state = sandbox
    intent = await edit(backend)
    request = client._request.side_effect
    post_attempts = []

    async def unauthorized(method, url, **kwargs):
        if method == "POST":
            post_attempts.append(kwargs["json"])
            raise ApiError("unauthorized", status_code=401)
        return await request(method, url, **kwargs)

    async def refresh(**kwargs):
        state.working["42"]["requestPrice"] = 148.5
        return "synthetic-refreshed-token"

    client._request.side_effect = unauthorized
    client.access_token = AsyncMock(side_effect=refresh)
    result = await execute(backend, intent)
    assert result.state is ExecutionState.REJECTED
    assert len(post_attempts) == 1 and not state.writes
    client.access_token.assert_awaited_once_with(force=True)


@pytest.mark.parametrize("prepare", [edit, cancel])
async def test_unresolved_create_cannot_be_edited_or_cancelled_by_its_discovered_id(
    sandbox, prepare,
):
    backend, _, state = sandbox
    intent = await backend.prepare_pending_order("USDJPY", 10000, "BUY", "LIMIT", 149)
    pending = backend._intents[intent.intent_id]
    backend._record_submission(pending)
    backend._submission_in_progress.clear()
    state.working["42"]["clientOrderId"] = pending.client_order_id
    with pytest.raises(ValueError, match="unresolved"):
        await prepare(backend)
    assert not state.writes


@pytest.mark.parametrize("changes", [{"contract": "EURUSD"}, {}])
async def test_edit_needs_a_fresh_exact_contract_quote(sandbox, changes):
    backend, _, state = sandbox
    quote = backend.latest_quote.return_value
    if changes:
        quote.contract = changes["contract"]
    else:
        quote.freshness.status = "STALE"
    with pytest.raises(ValueError, match="fresh quote"):
        await edit(backend)
    assert not state.writes


async def test_legacy_journal_is_verifiable_but_cannot_reconcile_without_original_state(sandbox):
    backend, _, state = sandbox
    intent = await edit(backend)
    pending = backend._intents[intent.intent_id]
    pending.intent.prior_order = None
    pending.approval_signature = approval_signature(backend.settings, pending.intent,
                                                  pending.client_order_id)
    backend._verify_pending(pending)
    backend._record_submission(pending)
    backend._submission_in_progress.clear()
    result = await backend.refresh_execution_status(intent.intent_id)
    assert result.state is ExecutionState.UNKNOWN and result.next_safe_action == "MANUAL_REVIEW"
    assert not state.writes


async def test_journal_exposes_bound_terms_without_credentials(sandbox):
    backend, _, _ = sandbox
    intent = await edit(backend)
    saved = json.loads(backend._journal_path.read_text())
    assert saved["intents"][intent.intent_id]["intent"]["prior_order"]["order_ref"] == "42"
    assert backend.settings.api_key not in backend._journal_path.read_text()
    body = mutation_request(intent, backend._intents[intent.intent_id].client_order_id)["body"]
    assert body["orderNo"] == "42" and body["price"] == 149.5
    assert "prior_order" not in body
