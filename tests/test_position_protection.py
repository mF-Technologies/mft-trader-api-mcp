import asyncio
import hashlib
import hmac
import json
import time
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from mcp.server.fastmcp.exceptions import ToolError
from mcp.shared.memory import create_connected_server_and_client_session
from mcp.types import ElicitResult

from trader_api_mcp.approval import approval_signature
from trader_api_mcp.backend import TraderBackend
from trader_api_mcp.chat import (
    approval_text,
    permits_trade_preparation,
    tool_selection_block_reason,
)
from trader_api_mcp.config import Settings
from trader_api_mcp.models import ExecutionState, Freshness, OrderIntent, Quote
from trader_api_mcp.server import create_server
from trader_api_mcp.telegram_demo import EXECUTION_TOOLS
from trader_api_mcp.trader_client import ApiError, TraderApiClient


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
    backend.latest_quote = AsyncMock(return_value=Quote(
        contract="LLG", bid=100, ask=100.5, price_tag_present=True,
        freshness=Freshness(status="FRESH", timestamp_ms=int(time.time() * 1000)),
    ))
    state = SimpleNamespace(
        detail={"orderNo": 42, "contractCode": "LLG", "buyOrSell": True, "amount": 10,
                "takeProfitPrice": -1, "takeProfitGoodTill": 0,
                "stopLossPrice": -1, "stopLossGoodTill": 0,
                "takeProfitOrder": None, "stopLossOrder": None},
        orders={}, response=httpx.Response(
            200, json={"limitOrderRef": "111", "stopOrderRef": "112"},
        ),
        submitted=None, publish=True, read_error=None,
    )

    async def request(method, url, **kwargs):
        if method == "POST":
            assert url == "https://fxserver.invalid/editDealOcoPair"
            assert kwargs["headers"] == {"Authorization": "Bearer test-access"}
            state.submitted = dict(kwargs["json"])
            if state.publish:
                publish_pair(state, state.submitted)
            if isinstance(state.response, BaseException):
                raise state.response
            return state.response
        if url.endswith("/positionDetail"):
            assert kwargs["params"]["ref"] == "42"
            if state.submitted and state.read_error:
                raise state.read_error
            if state.detail is None:
                raise ApiError("position not found", status_code=404)
            return httpx.Response(200, json=state.detail)
        if url.endswith("/getOrderDetail"):
            assert kwargs["params"]["type"] == "1"
            return httpx.Response(200, json=state.orders.get(kwargs["params"]["ref"]))
        raise AssertionError(f"Unexpected route: {url}")

    client._request = AsyncMock(side_effect=request)
    try:
        yield backend, client, state
    finally:
        await client.__aexit__(None, None, None)


def publish_pair(state, body, *, client_id=True, tp_ref="111", sl_ref="112"):
    for prefix, reference in (("takeProfit", tp_ref), ("stopLoss", sl_ref)):
        state.detail[prefix + "Order"] = {
            "orderNo": int(reference), "contractCode": state.detail["contractCode"],
            "buyOrSell": not state.detail["buyOrSell"], "amount": state.detail["amount"],
            "limitOrStop": prefix == "takeProfit", "requestPrice": body[prefix + "Price"],
            "goodTill": 0, "liquidationRef": "42|10.000000,",
        }
        state.orders[reference] = {
            "ref": int(reference), "contract": state.detail["contractCode"],
            "buyOrSell": not state.detail["buyOrSell"], "amount": state.detail["amount"],
            "liqList": "42|10.000000,", "limitOrStop": prefix == "stopLoss",
            "requestPrice": body[prefix + "Price"], "good": body[prefix + "GoodTill"],
            "goodTill": None,
        }
        if client_id:
            state.orders[reference]["clientOrderId"] = body["clientOrderId"]


async def prepare(backend, **options):
    values = {"take_profit_price": 110, "stop_loss_price": 90}
    return await backend.prepare_position_protection(" 42 ", **dict(values, **options))


async def execute(backend, intent, approved=True):
    return await backend.execute_position_protection(
        intent.intent_id, intent.confirmation_token, approved,
    )


def writes(client):
    return [call for call in client._request.await_args_list if call.args[0] == "POST"]


@pytest.mark.parametrize("accept", [True, False])
async def test_set_position_protection_form_binds_both_legs(sandbox, monkeypatch, accept):
    backend, client, state = sandbox
    backend.start, backend.close = AsyncMock(), AsyncMock()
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
        args = {"action": "preview", "position_ref": "42", "take_profit_price": 110}
        assert (await session.call_tool("set_position_protection", {"request": args})).isError
        preview = await session.call_tool("set_position_protection", {
            "request": dict(args, stop_loss_price=90),
        })
        assert not preview.isError, preview.content
        terms = preview.structuredContent["result"]
        assert {"intent_id", "confirmation_token"}.isdisjoint(terms)
        assert not writes(client)
        order_id = terms["client_order_id"]
        request = {"request": {"action": "submit", "client_order_id": order_id}}
        assert (await session.call_tool("close_position", request)).isError
        assert not forms
        result = await session.call_tool("set_position_protection", request)
        assert result.isError is not accept
        if accept:
            assert result.structuredContent["result"]["state"] == "EXECUTED"
            assert state.submitted == dict(terms["changes"], orderNo="42", clientOrderId=order_id)
        assert (await session.call_tool("set_position_protection", request)).isError
    [form] = forms
    assert form["prior_position"] == terms["prior_position"]
    assert form["details"] == terms["changes"]
    assert len(writes(client)) == int(accept)


@pytest.mark.parametrize("policy", [0, 1, 2])
@pytest.mark.parametrize("side", ["BUY", "SELL"])
async def test_pair_is_explicit_approved_once_and_read_back(sandbox, policy, side):
    backend, client, state = sandbox
    state.detail["buyOrSell"] = side == "BUY"
    intent = await prepare(
        backend, take_profit_price=110 if side == "BUY" else 90,
        stop_loss_price=90 if side == "BUY" else 110,
        take_profit_good_till=policy, stop_loss_good_till=policy,
    )
    assert intent.contract == "LLG" and intent.order_ref == "42" and intent.amount == 10
    assert intent.account_binding.environment == "unverified"
    assert intent.prior_position.terms == dict.fromkeys(intent.details)
    assert intent.request_hash and not writes(client)
    result = await execute(backend, intent)
    assert state.submitted == dict(
        intent.details, orderNo="42", clientOrderId=result.client_order_id,
    )
    assert result.state == ExecutionState.EXECUTED
    assert result.reference == "42"
    assert result.protection.requested == result.protection.observed == intent.details
    assert result.confirmation_evidence == "MATCHED_POSITION_PROTECTION"
    assert result.details["correlation_verified"] is True
    assert await execute(backend, intent) == result and len(writes(client)) == 1
    assert "test-key" not in backend._journal_path.read_text()


async def test_explicitly_preserved_partner_includes_prior_price_and_policy(sandbox):
    backend, client, state = sandbox
    publish_pair(state, {"clientOrderId": 8, "takeProfitPrice": 108, "takeProfitGoodTill": 2,
                         "stopLossPrice": 90, "stopLossGoodTill": 1},
                 tp_ref="11", sl_ref="12")
    intent = await prepare(backend)
    assert intent.prior_position.terms["takeProfitPrice"] == 108
    assert intent.prior_position.terms["takeProfitGoodTill"] == 2
    assert intent.prior_position.order_refs == {"takeProfit": "11", "stopLoss": "12"}
    summary = approval_text(intent.model_dump(mode="json"), "en")
    assert "TP: 108 (Day End); SET/CHANGE" in summary
    assert "SL: 90 (Cancel); UNCHANGED" in summary
    result = await execute(backend, intent)
    assert result.state == ExecutionState.EXECUTED and len(writes(client)) == 1


@pytest.mark.parametrize("side", ["BUY", "SELL"])
async def test_webproxy_order_types_differ_from_fxserver_attached_protection(sandbox, side):
    backend, client, state = sandbox
    state.detail["buyOrSell"] = side == "BUY"
    publish_pair(state, {
        "clientOrderId": 8, "takeProfitPrice": 108 if side == "BUY" else 92,
        "takeProfitGoodTill": 2, "stopLossPrice": 92 if side == "BUY" else 108,
        "stopLossGoodTill": 1,
    }, tp_ref="11", sl_ref="12")
    assert state.detail["takeProfitOrder"]["limitOrStop"] is True
    assert state.detail["stopLossOrder"]["limitOrStop"] is False
    assert state.orders["11"]["limitOrStop"] is False
    assert state.orders["12"]["limitOrStop"] is True
    intent = await prepare(
        backend, take_profit_price=110 if side == "BUY" else 90,
        stop_loss_price=90 if side == "BUY" else 110,
    )
    assert intent.prior_position.source == "LINKED_WORKING_ORDER_DETAIL"
    assert intent.prior_position.terms["takeProfitGoodTill"] == 2
    assert intent.prior_position.terms["stopLossGoodTill"] == 1
    assert state.detail["takeProfitOrder"]["goodTill"] == 0
    result = await execute(backend, intent)
    assert result.state == ExecutionState.EXECUTED
    assert result.protection.observed == intent.details
    assert result.details["correlation_verified"] is True
    assert len(writes(client)) == 1


@pytest.mark.parametrize("prefix", ["takeProfit", "stopLoss"])
@pytest.mark.parametrize("kind", [None, 0, 1, "true", "false"])
async def test_malformed_webproxy_order_type_blocks_preparation(sandbox, prefix, kind):
    backend, client, state = sandbox
    publish_pair(state, {"clientOrderId": 8, "takeProfitPrice": 108, "takeProfitGoodTill": 1,
                         "stopLossPrice": 92, "stopLossGoodTill": 1},
                 tp_ref="11", sl_ref="12")
    state.orders["11" if prefix == "takeProfit" else "12"]["limitOrStop"] = kind
    with pytest.raises(ValueError, match="unavailable"):
        await prepare(backend)
    assert not backend._intents and not writes(client)


@pytest.mark.parametrize("options", [
    {"take_profit_price": 0}, {"stop_loss_price": -1}, {"take_profit_price": None},
    {"stop_loss_price": None}, {"take_profit_price": True},
    {"take_profit_price": float("nan")}, {"stop_loss_price": float("inf")},
    {"take_profit_good_till": True}, {"stop_loss_good_till": 3},
    {"take_profit_price": 100.5}, {"stop_loss_price": 100},
])
async def test_unsupported_removal_and_invalid_terms_have_zero_writes(sandbox, options):
    backend, client, _ = sandbox
    with pytest.raises(ValueError):
        await prepare(backend, **options)
    assert not backend._intents and not writes(client)


@pytest.mark.parametrize("change", [
    {"amount": 5}, {"contractCode": "USDJPY"}, {"buyOrSell": False},
    {"orderNo": 43}, {"stopLossOrder": {"orderNo": 999}},
])
async def test_concurrent_position_changes_block_dispatch(sandbox, change):
    backend, client, state = sandbox
    intent = await prepare(backend)
    state.detail.update(change)
    result = await execute(backend, intent)
    assert result.state == ExecutionState.REJECTED
    assert result.confirmation_evidence == "LOCAL_GUARD_REJECTION"
    assert not writes(client)


async def test_closed_position_cannot_be_prepared_or_modified(sandbox):
    backend, client, state = sandbox
    intent = await prepare(backend)
    state.detail = None
    with pytest.raises(ValueError, match="closed"):
        await prepare(backend)
    assert (await execute(backend, intent)).state == ExecutionState.REJECTED
    assert not writes(client)


@pytest.mark.parametrize("failure", ["deny", "token", "expiry", "account", "price", "prior",
                                     "reference", "trading"])
async def test_exact_approval_binding_blocks_altered_intents(sandbox, failure, monkeypatch):
    backend, client, _ = sandbox
    intent = await prepare(backend)
    pending = backend._intents[intent.intent_id]
    if failure == "expiry":
        monkeypatch.setattr("trader_api_mcp.backend.time.time", lambda: intent.expires_at + 1)
    elif failure == "account":
        backend.settings = replace(backend.settings, username="other")
    elif failure == "price":
        pending.intent.details["stopLossPrice"] = 89
    elif failure == "prior":
        pending.intent.prior_position.terms["stopLossPrice"] = 80
    elif failure == "reference":
        pending.intent.order_ref = "43"
    elif failure == "trading":
        backend.settings = replace(backend.settings, enable_trading=False)
    if failure == "token":
        intent.confirmation_token = "wrong"
    with pytest.raises((PermissionError, ValueError)):
        await execute(backend, intent, approved=failure != "deny")
    assert not writes(client)


@pytest.mark.parametrize("response", [httpx.Response(200, content=b""),
                                      httpx.Response(202, json={"limitOrderRef": "111"}),
                                      httpx.Response(200, content=b"bad json"),
                                      TimeoutError(), ApiError("busy", status_code=503),
                                      ApiError("duplicate", status_code=409)])
async def test_ambiguous_submission_needs_original_correlation_and_never_repeats(sandbox, response):
    backend, client, state = sandbox
    intent = await prepare(backend)
    state.publish = False
    state.response = response
    result = await execute(backend, intent)
    assert result.state == ExecutionState.UNKNOWN and result.reference == "42"
    body = state.submitted
    assert len(writes(client)) == 1
    restarted = TraderBackend(backend.settings)
    restarted._client = client
    restarted._load_journal()
    assert restarted._intents[intent.intent_id].intent.prior_position == intent.prior_position
    publish_pair(state, body, client_id=False)
    result = await restarted.refresh_execution_status(intent.intent_id)
    assert result.state == ExecutionState.UNKNOWN
    publish_pair(state, body)
    result = await restarted.refresh_execution_status(intent.intent_id)
    assert result.state == ExecutionState.EXECUTED
    assert result.client_order_id == body["clientOrderId"]
    assert await execute(restarted, intent) == result and len(writes(client)) == 1


@pytest.mark.parametrize("response", [
    httpx.Response(200, json={"limitOrderRef": "111", "stopOrderRef": "112"}),
    httpx.Response(202, content=b""), TimeoutError(), ApiError("busy", status_code=503),
])
@pytest.mark.parametrize("restart", [False, True])
async def test_original_pair_waits_for_delayed_update_without_another_write(
    sandbox, response, restart,
):
    backend, client, state = sandbox
    publish_pair(state, {"clientOrderId": 8, "takeProfitPrice": 108, "takeProfitGoodTill": 2,
                         "stopLossPrice": 90, "stopLossGoodTill": 1},
                 tp_ref="11", sl_ref="12")
    intent = await prepare(backend)
    state.publish = False
    state.response = response
    result = await execute(backend, intent)
    assert result.state == ExecutionState.UNKNOWN
    assert result.protection.status == "UNKNOWN"
    assert result.protection.observed == intent.prior_position.terms
    assert result.next_safe_action == "CHECK_EXECUTION_STATUS"
    assert result.retry_after_seconds == 30
    assert not result.details["protection_review_required"]
    if restart:
        backend = TraderBackend(backend.settings)
        backend._client = client
        backend._load_journal()
    original_read = backend.position_detail
    reads = 0

    async def delayed_update(reference):
        nonlocal reads
        reads += 1
        if reads == 3:
            publish_pair(state, state.submitted)
        return await original_read(reference)

    backend.position_detail = delayed_update
    result = await backend.refresh_execution_status(intent.intent_id)
    assert result.state == ExecutionState.EXECUTED
    assert result.protection.status == "VERIFIED"
    assert result.reconciliation_attempts == 3
    assert result.client_order_id == state.submitted["clientOrderId"]
    assert await execute(backend, intent) == result and len(writes(client)) == 1


async def test_unchanged_pair_read_back_remains_bounded_and_unresolved(sandbox):
    backend, client, state = sandbox
    publish_pair(state, {"clientOrderId": 8, "takeProfitPrice": 108, "takeProfitGoodTill": 1,
                         "stopLossPrice": 90, "stopLossGoodTill": 1},
                 tp_ref="11", sl_ref="12")
    intent = await prepare(backend)
    state.publish = False
    state.response = httpx.Response(202, content=b"")
    await execute(backend, intent)
    result = await backend.refresh_execution_status(intent.intent_id)
    assert result.state == ExecutionState.UNKNOWN
    assert result.protection.status == "UNKNOWN"
    assert result.next_safe_action == "CHECK_EXECUTION_STATUS"
    assert result.reconciliation_attempts == 4
    with pytest.raises(ValueError, match="unresolved"):
        await prepare(backend)
    assert len(writes(client)) == 1


@pytest.mark.parametrize("retain_original_refs", [False, True])
async def test_correlated_wrong_terms_still_require_manual_review(sandbox, retain_original_refs):
    backend, client, state = sandbox
    publish_pair(state, {"clientOrderId": 8, "takeProfitPrice": 108, "takeProfitGoodTill": 1,
                         "stopLossPrice": 90, "stopLossGoodTill": 1},
                 tp_ref="11", sl_ref="12")
    intent = await prepare(backend)
    original = client._request.side_effect

    async def wrong_update(method, url, **kwargs):
        response = await original(method, url, **kwargs)
        if method == "POST":
            if retain_original_refs:
                publish_pair(state, dict(state.submitted, takeProfitPrice=108),
                             tp_ref="11", sl_ref="12")
                return httpx.Response(200, json={"limitOrderRef": "11", "stopOrderRef": "12"})
            state.orders["111"]["requestPrice"] = 109
        return response

    client._request.side_effect = wrong_update
    result = await execute(backend, intent)
    assert result.state == ExecutionState.UNKNOWN
    assert result.protection.status == "MISMATCH"
    assert result.details["correlation_verified"]
    assert result.next_safe_action == "MANUAL_REVIEW"
    assert result.retry_after_seconds is None
    assert await execute(backend, intent) == result and len(writes(client)) == 1


async def test_unrelated_protection_change_is_not_treated_as_delayed_read_back(sandbox):
    backend, client, state = sandbox
    prior_body = {"clientOrderId": 8, "takeProfitPrice": 108, "takeProfitGoodTill": 1,
                  "stopLossPrice": 90, "stopLossGoodTill": 1}
    publish_pair(state, prior_body, tp_ref="11", sl_ref="12")
    intent = await prepare(backend)
    original = client._request.side_effect

    async def unrelated_update(method, url, **kwargs):
        response = await original(method, url, **kwargs)
        if method == "POST":
            state.orders["111"]["requestPrice"] = 109
            state.orders["111"]["clientOrderId"] = 999
        return response

    client._request.side_effect = unrelated_update
    result = await execute(backend, intent)
    assert result.protection.status == "MISMATCH"
    assert not result.details["correlation_verified"]
    assert result.next_safe_action == "MANUAL_REVIEW"
    publish_pair(state, prior_body, tp_ref="11", sl_ref="12")
    result = await backend.refresh_execution_status(intent.intent_id)
    assert result.state == ExecutionState.UNKNOWN
    assert result.next_safe_action == "MANUAL_REVIEW"
    assert result.details["protection_review_required"]
    assert len(writes(client)) == 1


async def test_returned_refs_can_correlate_even_if_read_schema_omits_client_id(sandbox):
    backend, client, state = sandbox
    intent = await prepare(backend)
    original = client._request.side_effect

    async def without_id(method, url, **kwargs):
        response = await original(method, url, **kwargs)
        if method == "POST":
            for order in state.orders.values():
                order.pop("clientOrderId")
        return response

    client._request.side_effect = without_id
    assert (await execute(backend, intent)).state == ExecutionState.EXECUTED


@pytest.mark.parametrize(("field", "value"), [
    ("requestPrice", 89), ("good", 0), ("liqList", "99|10,"), ("amount", 5),
    ("buyOrSell", True), ("contract", "USDJPY"), ("limitOrStop", False),
    ("clientOrderId", 999), ("ref", 999),
])
async def test_wrong_or_changed_linked_order_cannot_confirm(sandbox, field, value):
    backend, client, state = sandbox
    intent = await prepare(backend)
    original = client._request.side_effect

    async def changed_order(method, url, **kwargs):
        response = await original(method, url, **kwargs)
        if method == "POST":
            state.orders["112"][field] = value
        return response

    client._request.side_effect = changed_order
    result = await execute(backend, intent)
    assert result.state == ExecutionState.UNKNOWN
    assert result.protection.status != "VERIFIED" or field == "clientOrderId"
    assert len(writes(client)) == 1
    assert await execute(backend, intent) == result


@pytest.mark.parametrize("status", [400, 404, 401])
async def test_definitive_api_rejection_does_not_claim_modification(sandbox, status):
    backend, client, state = sandbox
    intent = await prepare(backend)
    state.publish = False
    state.response = ApiError("invalid", status_code=status)
    # Token refresh fails before a second dispatch in the unauthorized case.
    client.access_token = AsyncMock(side_effect=ApiError("invalid", status_code=status))
    result = await execute(backend, intent)
    assert result.state == ExecutionState.REJECTED
    assert result.protection.status == "UNKNOWN" and len(writes(client)) == 1


async def test_unknown_on_same_position_blocks_another_intent(sandbox):
    backend, client, state = sandbox
    first = await prepare(backend)
    second = await prepare(backend)
    state.publish = False
    state.response = httpx.Response(202, content=b"")
    assert (await execute(backend, first)).state == ExecutionState.UNKNOWN
    assert (await execute(backend, second)).state == ExecutionState.REJECTED
    with pytest.raises(ValueError, match="unresolved"):
        await prepare(backend)
    assert len(writes(client)) == 1


async def test_concurrent_calls_submit_the_same_intent_once(sandbox):
    backend, client, _ = sandbox
    intent = await prepare(backend)
    results = await asyncio.gather(execute(backend, intent), execute(backend, intent))
    assert results[0] == results[1] and len(writes(client)) == 1


async def test_cancelled_submission_survives_restart_without_replay(sandbox):
    backend, client, state = sandbox
    intent = await prepare(backend)
    state.response = asyncio.CancelledError()
    with pytest.raises(asyncio.CancelledError):
        await execute(backend, intent)
    restarted = TraderBackend(backend.settings)
    restarted._client = client
    restarted._load_journal()
    assert restarted.execution_status(intent.intent_id).state == ExecutionState.UNKNOWN
    result = await restarted.refresh_execution_status(intent.intent_id)
    assert result.state == ExecutionState.EXECUTED and len(writes(client)) == 1


async def test_read_error_retains_original_response_refs_for_later_reconciliation(sandbox):
    backend, client, state = sandbox
    intent = await prepare(backend)
    state.read_error = ApiError("private read failure", status_code=503)
    result = await execute(backend, intent)
    assert result.state == ExecutionState.UNKNOWN
    assert result.details["response_order_refs"] == {"takeProfit": "111", "stopLoss": "112"}
    assert "private read failure" not in result.model_dump_json()
    state.read_error = None
    result = await backend.refresh_execution_status(intent.intent_id)
    assert result.state == ExecutionState.EXECUTED
    assert len(writes(client)) == 1


async def test_stale_quote_after_slow_prior_state_read_blocks_dispatch(sandbox):
    backend, client, _ = sandbox
    intent = await prepare(backend)
    backend.latest_quote.return_value.freshness.timestamp_ms = int(time.time() * 1000) - 60_000
    assert (await execute(backend, intent)).state == ExecutionState.REJECTED
    assert not writes(client)


async def test_401_refresh_rechecks_changed_prior_state_without_second_dispatch(sandbox):
    backend, client, state = sandbox
    intent = await prepare(backend)
    state.publish = False
    state.response = ApiError("unauthorized", status_code=401)

    async def refresh(**_kwargs):
        state.detail["amount"] = 5
        return "fresh-access"

    client.access_token = AsyncMock(side_effect=refresh)
    result = await execute(backend, intent)
    assert result.state == ExecutionState.REJECTED
    assert result.confirmation_evidence == "LOCAL_GUARD_REJECTION"
    assert len(writes(client)) == 1


async def test_conflicting_response_refs_do_not_override_readback_identity(sandbox):
    backend, client, state = sandbox
    intent = await prepare(backend)
    state.response = httpx.Response(200, json={"limitOrderRef": "999", "stopOrderRef": "112"})
    result = await execute(backend, intent)
    assert result.state == ExecutionState.UNKNOWN
    assert result.protection.status == "VERIFIED"
    assert not result.details["correlation_verified"] and len(writes(client)) == 1


async def test_unchanged_link_refs_cannot_hide_a_concurrent_order_edit(sandbox):
    backend, client, state = sandbox
    publish_pair(state, {"clientOrderId": 8, "takeProfitPrice": 108, "takeProfitGoodTill": 2,
                         "stopLossPrice": 90, "stopLossGoodTill": 1},
                 tp_ref="11", sl_ref="12")
    original = client._request.side_effect
    calls = 0

    async def changed_order(method, url, **kwargs):
        nonlocal calls
        if url.endswith("getOrderDetail") and kwargs["params"]["ref"] == "11":
            calls += 1
            if calls == 2:
                state.orders["11"]["requestPrice"] = 109
        return await original(method, url, **kwargs)

    client._request.side_effect = changed_order
    with pytest.raises(ValueError, match="changed during"):
        await prepare(backend)
    assert not writes(client)


@pytest.mark.parametrize(("field", "value"), [("good", True), ("client_order_id", 9)])
async def test_reread_rejects_malformed_policy_or_changed_client_id_alias(sandbox, field, value):
    backend, client, state = sandbox
    publish_pair(state, {"clientOrderId": 8, "takeProfitPrice": 108, "takeProfitGoodTill": 1,
                         "stopLossPrice": 90, "stopLossGoodTill": 1},
                 tp_ref="11", sl_ref="12")
    if field == "client_order_id":
        for order in state.orders.values():
            order["client_order_id"] = order.pop("clientOrderId")
    original = client._request.side_effect
    count = 0

    async def malformed_reread(method, url, **kwargs):
        nonlocal count
        if url.endswith("getOrderDetail") and kwargs["params"]["ref"] == "11":
            count += 1
            if count == 2:
                state.orders["11"][field] = value
        return await original(method, url, **kwargs)

    client._request.side_effect = malformed_reread
    with pytest.raises(ValueError, match="changed during"):
        await prepare(backend)
    assert not writes(client)


@pytest.mark.parametrize("prompt", [
    "Set SL/TP on position 42 to 90 and 110", "Update my stop loss on position 42",
    "設定倉位 42 止損 90 同止盈 110", "修改持仓 42 止损 90 和止盈 110",
])
def test_explicit_protection_change_can_reach_preparation(prompt):
    assert permits_trade_preparation(prompt)


@pytest.mark.parametrize("prompt", [
    "Do not change stop loss on position 42", "Can I set SL/TP on position 42?",
    "Explain how to update stop loss", "不要修改倉位 42 止損", "唔好改 SL 90",
    "不要設定倉位 42 的止損", "不要调整持仓 42 的止损", "唔好調整倉位 42 止損",
    "唔好 設定倉位 42 止損", "請勿調整倉位 42 止盈", "请勿设置持仓 42 止损",
    "不想设置持仓 42 止损", "唔想修改倉位 42 止損",
])
def test_information_and_denial_do_not_authorize_preparation(prompt):
    allowed = permits_trade_preparation(prompt)
    assert not allowed
    assert tool_selection_block_reason(["prepare_position_protection"], allowed) is not None


async def test_schema_rejects_null_removal_before_backend_starts(sandbox, monkeypatch):
    backend, client, _ = sandbox
    backend.start = AsyncMock()
    monkeypatch.setattr("trader_api_mcp.server.TraderBackend", lambda _: backend)
    server = create_server(backend.settings)
    tool = server._tool_manager.get_tool("prepare_position_protection")
    assert tool.annotations.readOnlyHint
    assert {"order_ref", "take_profit_price", "stop_loss_price"} <= set(tool.parameters["required"])
    with pytest.raises(ToolError):
        await server._tool_manager.call_tool("prepare_position_protection", {
            "order_ref": "42", "take_profit_price": None, "stop_loss_price": 90,
        })
    backend.start.assert_not_awaited()
    assert not writes(client)


@pytest.mark.parametrize("language", ["en", "zh-Hant", "zh-Hans"])
async def test_chat_reviews_unknown_prior_and_routes_exact_approval(sandbox, language):
    backend, _, _ = sandbox
    intent = await prepare(backend)
    card = approval_text(intent.model_dump(mode="json"), language)
    assert "UNREPORTED" in card and "SET/CHANGE" in card
    assert "1 (Cancel)" in card and "42" in card
    assert intent.confirmation_token not in card
    assert EXECUTION_TOOLS["prepare_position_protection"] == "execute_position_protection"
    assert tool_selection_block_reason(
        ["prepare_position_protection", "prepare_market_order"], True,
    ) is not None
    journal = json.loads(backend._journal_path.read_text())
    assert journal["intents"][intent.intent_id]["intent"]["prior_position"]["position_ref"] == "42"


async def test_existing_journals_keep_their_original_approval_signature(sandbox):
    backend, _, _ = sandbox
    # Reproduce the previous signature payload before prior_position was added to OrderIntent.
    intent = await backend._save_prepared(OrderIntent(
        intent_id="legacy-cancel", confirmation_token="legacy-token", operation="cancel_order",
        contract="", amount=0, order_ref="55", expires_at=time.time() + 120,
        details={"orderNo": "55", "comment": "user requested cancellation"},
    ), None)
    old_intent = intent.model_dump(mode="json", exclude={
        "prior_position", "position_reduction", "prior_order",
    })
    data = json.dumps({"intent": old_intent, "client_order_id": None},
                      sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False)
    old_signature = hmac.new(
        backend.settings.api_key.encode(), b"prepared-approval-v1:" + data.encode(), hashlib.sha256,
    ).hexdigest()
    assert approval_signature(backend.settings, intent, None) == old_signature
    journal = json.loads(backend._journal_path.read_text())
    record = journal["intents"][intent.intent_id]
    record["intent"] = old_intent
    record["approval_signature"] = old_signature
    backend._journal_path.write_text(json.dumps(journal))
    restarted = TraderBackend(backend.settings)
    restarted._load_journal()
    restarted._verify_pending(restarted._intents[intent.intent_id])


async def test_host_tool_round_trip_denies_before_exact_approval(sandbox, monkeypatch):
    backend, client, _ = sandbox
    backend.start = AsyncMock()
    monkeypatch.setattr("trader_api_mcp.server.TraderBackend", lambda _: backend)
    server = create_server(backend.settings)
    intent = await server._tool_manager.call_tool("prepare_position_protection", {
        "order_ref": "42", "take_profit_price": 110, "stop_loss_price": 90,
    })
    args = {"intent_id": intent.intent_id, "confirmation_token": intent.confirmation_token}
    with pytest.raises(ToolError, match="approval"):
        await server._tool_manager.call_tool("execute_position_protection", args)
    assert not writes(client)
    async def consent(_ctx, _params):
        return ElicitResult(action="accept", content={"approve": True})

    async with create_connected_server_and_client_session(
        server, elicitation_callback=consent,
    ) as session:
        reply = await session.call_tool("execute_position_protection", {**args, "approved": True})
        assert not reply.isError
        result = reply.structuredContent
    assert result["state"] == "EXECUTED"
    cached = await server._tool_manager.call_tool("get_execution_status", {
        "intent_id": intent.intent_id,
    })
    assert cached.model_dump(mode="json") == result and len(writes(client)) == 1
