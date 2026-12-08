import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from trader_api_mcp.backend import TraderBackend, _PendingIntent
from trader_api_mcp.config import Settings
from trader_api_mcp.models import ExecutionResult, ExecutionState, OrderIntent, PositionReduction
from trader_api_mcp.pending_orders import read_order_state
from trader_api_mcp.trader_client import ApiError, TraderApiClient


def backend_for(tmp_path) -> TraderBackend:
    backend = TraderBackend(Settings(
        environment="demo", api_key="test-key", username="user", trade_key="trade",
        web_proxy_url="https://example.invalid", fxserver_rest_url="https://example.invalid",
        fxserver_ws_url="wss://example.invalid", price_agent_ws_url="wss://example.invalid",
        chart_server_url="https://example.invalid", enable_trading=True,
        require_confirmation=True, journal_path=str(tmp_path / "executions.json"),
    ))
    backend.contract_settings = AsyncMock(return_value=[{
        "market": "LLG", "contractSize": 1, "minTradeLot": 1, "minLotIncrementUnit": 1,
    }])
    backend._liquidation_read = AsyncMock(return_value={"liquidations": []})
    return backend


def seed_execution(backend, operation="market_order", *, state=ExecutionState.UNKNOWN):
    intent = OrderIntent(
        intent_id="intent", confirmation_token="approval", operation=operation,
        contract="LLG", amount=10, side="BUY", order_ref="position-42",
        expires_at=9_999_999_999,
        details={} if operation == "market_order" else {"orderNo": "position-42", "price": 100.5},
        position_reduction=PositionReduction(
            position_ref="position-42", contract="LLG", side="BUY", prior_amount=10,
            requested_close_amount=10, expected_remaining_amount=0,
        ) if operation == "liquidation" else None,
    )
    backend._intents[intent.intent_id] = _PendingIntent(
        intent=intent, client_order_id=42, position_refs_before_submission=(),
    )
    backend._bind_pending(backend._intents[intent.intent_id])
    backend._results[intent.intent_id] = ExecutionResult(
        intent_id=intent.intent_id, state=state, operation=operation,
        client_order_id=42, message="Submitted without reliable confirmation.",
    )
    return intent


@pytest.fixture
def fast_poll(monkeypatch):
    monkeypatch.setattr("trader_api_mcp.reconciliation.RETRY_DELAY_SECONDS", 0)


async def test_delayed_deal_uses_bounded_reads_and_exposes_evidence(tmp_path, fast_poll):
    backend = backend_for(tmp_path)
    seed_execution(backend)
    client = SimpleNamespace(add_market_deal=AsyncMock())
    backend._client = client
    backend._reconcile_market_deal = AsyncMock(side_effect=[None, None, "deal-42"])
    result = await backend.refresh_execution_status("intent")
    assert result.state is ExecutionState.EXECUTED
    assert result.reference == "deal-42"
    assert result.confirmation_evidence == "MATCHED_ACCOUNT_POSITION"
    assert result.last_checked_at_ms is not None
    assert result.reconciliation_attempts == 3
    assert result.next_safe_action == "NONE"
    assert result.retry_after_seconds is None
    assert result.last_check_error is None
    client.add_market_deal.assert_not_awaited()
    assert all(call.args[0].client_order_id == 42
               for call in backend._reconcile_market_deal.await_args_list)


async def test_exhausted_reads_survive_restart_without_resubmitting(tmp_path, fast_poll):
    backend = backend_for(tmp_path)
    seed_execution(backend)
    backend._reconcile_market_deal = AsyncMock(return_value=None)
    result = await backend.refresh_execution_status("intent")
    assert result.state is ExecutionState.UNKNOWN
    assert result.reconciliation_attempts == 3
    assert result.next_safe_action == "CHECK_EXECUTION_STATUS"
    assert result.retry_after_seconds == 30
    assert result.confirmation_evidence == "NONE"
    assert backend._reconcile_market_deal.await_count == 3

    restarted = backend_for(tmp_path)
    restarted._load_journal()
    assert restarted.execution_status("intent") == result
    assert restarted._intents["intent"].client_order_id == 42
    restarted._client = SimpleNamespace(add_market_deal=AsyncMock())
    restarted._reconcile_market_deal = AsyncMock(return_value="deal-42")
    confirmed = await restarted.refresh_execution_status("intent")
    assert confirmed.state is ExecutionState.EXECUTED
    assert confirmed.reconciliation_attempts == 4
    assert confirmed.client_order_id == 42
    restarted._client.add_market_deal.assert_not_awaited()
    assert await restarted.execute_market_order("intent", "approval", True) == confirmed
    restarted._client.add_market_deal.assert_not_awaited()


@pytest.mark.parametrize("status", [404, 429, 500, 503])
async def test_read_errors_keep_unknown_and_do_not_expose_response(tmp_path, fast_poll, status):
    backend = backend_for(tmp_path)
    seed_execution(backend)
    backend._reconcile_market_deal = AsyncMock(
        side_effect=ApiError("sensitive response text", status_code=status),
    )
    result = await backend.refresh_execution_status("intent")
    assert result.state is ExecutionState.UNKNOWN
    assert result.next_safe_action == "CHECK_EXECUTION_STATUS"
    assert result.reconciliation_attempts == 3
    assert result.last_checked_at_ms is not None
    assert str(status) in result.last_check_error
    assert "sensitive" not in result.model_dump_json()
    assert backend._intents["intent"].client_order_id == 42


async def test_permission_error_requires_manual_review_without_claiming_rejection(
    tmp_path, fast_poll,
):
    backend = backend_for(tmp_path)
    seed_execution(backend)
    backend._reconcile_market_deal = AsyncMock(
        side_effect=ApiError("unauthorized", status_code=401),
    )
    result = await backend.refresh_execution_status("intent")
    assert result.state is ExecutionState.UNKNOWN
    assert result.next_safe_action == "MANUAL_REVIEW"
    assert result.reconciliation_attempts == 1
    assert result.retry_after_seconds is None


async def test_read_timeout_is_bounded_and_retains_journal(tmp_path, fast_poll, monkeypatch):
    monkeypatch.setattr("trader_api_mcp.reconciliation.READ_TIMEOUT_SECONDS", .01)
    backend = backend_for(tmp_path)
    seed_execution(backend)

    async def stalled(pending):
        await asyncio.Event().wait()

    backend._reconcile_market_deal = AsyncMock(side_effect=stalled)
    result = await asyncio.wait_for(backend.refresh_execution_status("intent"), timeout=1)
    assert result.state is ExecutionState.UNKNOWN
    assert result.reconciliation_attempts == 3
    assert result.last_check_error == "Read-back timed out."
    restarted = backend_for(tmp_path)
    restarted._load_journal()
    assert restarted.execution_status("intent") == result


async def test_detail_404_does_not_prove_position_closed(tmp_path, fast_poll):
    backend = backend_for(tmp_path)
    seed_execution(backend, "liquidation")
    backend._client = SimpleNamespace(
        get_position_detail=AsyncMock(return_value=None),
        get_positions=AsyncMock(return_value=[{"ref": "position-42"}]),
        liquidate_market_deal=AsyncMock(),
    )
    backend._execution_positions = backend._client.get_positions
    result = await backend.refresh_execution_status("intent")
    assert result.state is ExecutionState.UNKNOWN
    assert result.confirmation_evidence == "NONE"
    assert backend._client.get_positions.await_count == 3
    backend._client.liquidate_market_deal.assert_not_awaited()


async def test_absence_without_execution_correlation_remains_unknown(tmp_path, fast_poll):
    backend = backend_for(tmp_path)
    seed_execution(backend, "liquidation")
    backend._client = SimpleNamespace(
        get_position_detail=AsyncMock(return_value=None),
        get_positions=AsyncMock(return_value=[]),
    )
    backend._execution_positions = backend._client.get_positions
    result = await backend.refresh_execution_status("intent")
    assert result.state is ExecutionState.UNKNOWN
    assert result.confirmation_evidence == "NONE"
    assert result.reference is None
    assert result.next_safe_action == "CHECK_EXECUTION_STATUS"


async def test_post_write_404_cannot_reject_submitted_deal(tmp_path):
    backend = backend_for(tmp_path)
    intent = seed_execution(backend)
    intent.expires_at = 9_999_999_999
    backend._results.clear()
    backend._client = SimpleNamespace(
        get_positions=AsyncMock(return_value=[]),
        add_market_deal=AsyncMock(return_value=None),
    )
    backend._reconcile_market_deal = AsyncMock(side_effect=ApiError("not ready", status_code=404))
    backend._execution_positions = backend._client.get_positions
    result = await backend.execute_market_order("intent", "approval", True)
    assert result.state is ExecutionState.UNKNOWN
    assert result.next_safe_action == "CHECK_EXECUTION_STATUS"
    assert result.confirmation_evidence == "NONE"
    assert backend._client.add_market_deal.await_count == 1


async def test_unknown_without_intent_requires_manual_review(tmp_path):
    backend = backend_for(tmp_path)
    seed_execution(backend)
    backend._intents.clear()
    result = await backend.refresh_execution_status("intent")
    assert result.state is ExecutionState.UNKNOWN
    assert result.next_safe_action == "MANUAL_REVIEW"
    assert result.reconciliation_attempts == 0
    assert result.last_checked_at_ms is None


@pytest.fixture
async def sdk_client():
    client = TraderApiClient(
        web_proxy_url="https://webproxy.invalid", fxserver_url="https://fxserver.invalid",
        chart_server_url="https://chart.invalid", api_key="test-key",
    )
    client._auth_headers = AsyncMock(return_value={"Authorization": "Bearer test-access"})
    try:
        yield client
    finally:
        await client.__aexit__(None, None, None)


def trade_record(reference, *, client_order_id=None):
    record = {"ref": reference, "contractCode": "LLG", "amount": 10, "buyOrSell": True}
    if client_order_id is not None:
        record["clientOrderId"] = client_order_id
    return record


@pytest.mark.parametrize(("status", "body"), [
    (200, {}),
    (200, None),
    (202, {}),
    (202, None),
    (202, {"type": "HEDGE", "ref": ["new-position"], "fail": []}),
    (202, {"type": "HEDGE", "ref": [], "fail": []}),
])
@pytest.mark.contract_replay
async def test_sdk_missing_deal_ref_excludes_existing_position(
    tmp_path, sdk_client, status, body, fast_poll,
):
    backend = backend_for(tmp_path)
    intent = seed_execution(backend)
    intent.expires_at = 9_999_999_999
    backend._results.clear()
    backend._client = sdk_client
    positions = [trade_record("old-position")]

    async def request(method, url, **kwargs):
        if method == "POST":
            assert url.endswith("/addDeal")
            assert kwargs["json"]["clientOrderId"] == 42
            positions.append(trade_record("new-position"))
            return httpx.Response(status, content=b"") if body is None else httpx.Response(
                status, json=body,
            )
        if url.endswith("/getPositionToday"):
            return httpx.Response(200, json={"positions": positions})
        if url.endswith("/getOrderToday"):
            return httpx.Response(200, json={})
        if url.endswith("/positionDetail"):
            assert kwargs["params"]["ref"] == "new-position"
            return httpx.Response(200, json=trade_record("new-position"))
        raise AssertionError(f"Unexpected route: {url}")

    sdk_client._request = AsyncMock(side_effect=request)
    result = await backend.execute_market_order("intent", "approval", True)
    if result.state is ExecutionState.UNKNOWN:
        result = await backend.refresh_execution_status("intent")
    assert result.state is ExecutionState.EXECUTED
    assert result.reference == "new-position"
    assert result.confirmation_evidence == "MATCHED_ACCOUNT_POSITION"
    assert backend._intents["intent"].position_refs_before_submission == ("old-position",)
    restarted = backend_for(tmp_path)
    restarted._load_journal()
    assert restarted._intents["intent"].position_refs_before_submission == ("old-position",)
    assert await backend.execute_market_order("intent", "approval", True) == result
    posts = [call for call in sdk_client._request.await_args_list if call.args[0] == "POST"]
    assert len(posts) == 1


@pytest.mark.parametrize("explicit_id", [False, True])
async def test_legacy_journal_needs_explicit_id_to_adopt_position(
    tmp_path, sdk_client, explicit_id, fast_poll,
):
    backend = backend_for(tmp_path)
    seed_execution(backend)
    backend._save_journal()
    payload = json.loads(backend._journal_path.read_text())
    payload["intents"]["intent"].pop("position_refs_before_submission")
    for field in (
        "last_checked_at_ms", "confirmation_evidence", "next_safe_action",
        "reconciliation_attempts", "retry_after_seconds", "last_check_error",
    ):
        payload["results"]["intent"].pop(field)
    backend._journal_path.write_text(json.dumps(payload))
    restarted = backend_for(tmp_path)
    restarted._load_journal()
    assert restarted.execution_status("intent").last_checked_at_ms is None
    assert restarted.execution_status("intent").confirmation_evidence == "NONE"
    restarted._client = sdk_client
    position = trade_record("position-42", client_order_id=42 if explicit_id else None)

    async def request(method, url, **kwargs):
        assert method == "GET"
        if url.endswith("/getPositionToday"):
            return httpx.Response(200, json={"positions": [position]})
        if url.endswith("/getOrderToday"):
            return httpx.Response(200, json={"executedOrders": [position]})
        if url.endswith("/positionDetail"):
            return httpx.Response(200, json=position)
        raise AssertionError(f"Unexpected route: {url}")

    sdk_client._request = AsyncMock(side_effect=request)
    result = await restarted.refresh_execution_status("intent")
    assert result.state is (ExecutionState.EXECUTED if explicit_id else ExecutionState.UNKNOWN)
    assert result.reference == ("position-42" if explicit_id else None)


@pytest.mark.parametrize("status", [200, 202])
@pytest.mark.parametrize("empty_body", [False, True])
@pytest.mark.parametrize("target_present", [False, True])
@pytest.mark.contract_replay
async def test_sdk_missing_liquidation_ref_checks_position_and_never_resubmits(
    tmp_path, sdk_client, fast_poll, status, empty_body, target_present,
):
    backend = backend_for(tmp_path)
    intent = seed_execution(backend, "liquidation")
    intent.expires_at = 9_999_999_999
    backend._results.clear()
    backend._client = sdk_client
    submitted = False

    async def request(method, url, **kwargs):
        nonlocal submitted
        if method == "POST":
            submitted = True
            assert url.endswith("/liquidate")
            assert kwargs["json"] == {
                "clientOrderId": 42, "priceMode": 1,
                "orderNo": "position-42", "amount": 10,
            }
            return httpx.Response(status, content=b"") if empty_body else httpx.Response(
                status, json={},
            )
        if url.endswith("/positionDetail"):
            assert kwargs["params"]["ref"] == "position-42"
            if not submitted:
                return httpx.Response(200, json={
                    "ref": "position-42", "contractCode": "LLG", "amount": 10, "buyOrSell": True,
                })
            raise ApiError("temporary missing detail", status_code=404)
        if url.endswith("/getPositionToday"):
            return httpx.Response(200, json={
                "positions": [trade_record("position-42")] if target_present else [],
            })
        raise AssertionError(f"Unexpected route: {url}")

    sdk_client._request = AsyncMock(side_effect=request)
    result = await backend.execute_liquidation("intent", "approval", True)
    if result.state is ExecutionState.UNKNOWN:
        result = await backend.refresh_execution_status("intent")
    assert result.state is ExecutionState.UNKNOWN
    assert result.reference is None
    assert result.confirmation_evidence == "NONE"
    assert result.next_safe_action == "CHECK_EXECUTION_STATUS"

    restarted = backend_for(tmp_path)
    restarted._load_journal()
    restarted._client = sdk_client
    assert restarted.execution_status("intent") == result
    assert await restarted.execute_liquidation("intent", "approval", True) == result
    posts = [call for call in sdk_client._request.await_args_list if call.args[0] == "POST"]
    assert len(posts) == 1


async def test_transient_visibility_without_execution_correlation_does_not_confirm(
    tmp_path, sdk_client, fast_poll,
):
    backend = backend_for(tmp_path)
    intent = seed_execution(backend, "liquidation")
    intent.expires_at = 9_999_999_999
    backend._results.clear()
    backend._client = sdk_client
    position_reads = iter([
        [{"ref": "position-42"}],
        [],
        [],
    ])
    submitted = False

    async def request(method, url, **kwargs):
        nonlocal submitted
        if method == "POST":
            submitted = True
            assert url.endswith("/liquidate")
            return httpx.Response(200, json={})
        if url.endswith("/positionDetail"):
            if not submitted:
                return httpx.Response(200, json={
                    "ref": "position-42", "contractCode": "LLG", "amount": 10, "buyOrSell": True,
                })
            raise ApiError("temporary missing detail", status_code=404)
        if url.endswith("/getPositionToday"):
            return httpx.Response(200, json={"positions": next(position_reads)})
        raise AssertionError(f"Unexpected route: {url}")

    sdk_client._request = AsyncMock(side_effect=request)
    result = await backend.execute_liquidation("intent", "approval", True)

    assert result.state is ExecutionState.UNKNOWN
    assert result.reference is None
    assert result.reconciled is False
    assert result.confirmation_evidence == "NONE"
    assert result.reconciliation_attempts == 3
    posts = [call for call in sdk_client._request.await_args_list if call.args[0] == "POST"]
    assert len(posts) == 1


async def test_submission_survives_cancellation_and_status_cannot_race_write(tmp_path):
    backend = backend_for(tmp_path)
    intent = seed_execution(backend)
    intent.expires_at = 9_999_999_999
    backend._results.clear()
    started = asyncio.Event()

    async def stalled(**kwargs):
        started.set()
        await asyncio.Event().wait()

    client = SimpleNamespace(
        get_positions=AsyncMock(return_value=[]),
        add_market_deal=AsyncMock(side_effect=stalled),
    )
    backend._client = client
    backend._reconcile_market_deal = AsyncMock(return_value="deal-42")
    backend._execution_positions = client.get_positions
    submission = asyncio.create_task(backend.execute_market_order("intent", "approval", True))
    try:
        await asyncio.wait_for(started.wait(), timeout=1)
        result = await backend.refresh_execution_status("intent")
        assert result.state is ExecutionState.UNKNOWN
        assert result.reconciliation_attempts == 0
        backend._reconcile_market_deal.assert_not_awaited()
        assert await backend.execute_market_order("intent", "approval", True) == result
    finally:
        submission.cancel()
        with pytest.raises(asyncio.CancelledError):
            await submission
    restarted = backend_for(tmp_path)
    restarted._load_journal()
    assert restarted.execution_status("intent").state is ExecutionState.UNKNOWN
    restarted._client = client
    restarted._reconcile_market_deal = AsyncMock(return_value="deal-42")
    assert (await restarted.refresh_execution_status("intent")).state is ExecutionState.EXECUTED
    assert client.add_market_deal.await_count == 1


async def test_submission_timeout_reconciles_without_second_write(tmp_path):
    backend = backend_for(tmp_path)
    intent = seed_execution(backend)
    intent.expires_at = 9_999_999_999
    backend._results.clear()
    backend._client = SimpleNamespace(
        get_positions=AsyncMock(return_value=[]),
        add_market_deal=AsyncMock(side_effect=TimeoutError("private transport details")),
    )
    backend._reconcile_market_deal = AsyncMock(return_value="deal-42")
    backend._execution_positions = backend._client.get_positions
    result = await backend.execute_market_order("intent", "approval", True)
    assert result.state is ExecutionState.EXECUTED
    assert result.client_order_id == 42
    assert result.confirmation_evidence == "MATCHED_ACCOUNT_POSITION"
    assert "private" not in result.model_dump_json()
    assert backend._client.add_market_deal.await_count == 1


async def test_approval_expiring_during_snapshot_prevents_write(tmp_path, monkeypatch):
    backend = backend_for(tmp_path)
    intent = seed_execution(backend)
    intent.expires_at = 9_999_999_999
    backend._results.clear()

    async def snapshot():
        monkeypatch.setattr("trader_api_mcp.backend.time.time", lambda: 10_000_000_000)
        return []

    backend._client = SimpleNamespace(
        get_positions=AsyncMock(side_effect=snapshot), add_market_deal=AsyncMock(),
    )
    backend._execution_positions = backend._client.get_positions
    with pytest.raises(ValueError, match="expired"):
        await backend.execute_market_order("intent", "approval", True)
    backend._client.add_market_deal.assert_not_awaited()
    assert backend.execution_status("intent") is None


@pytest.mark.contract_replay
@pytest.mark.parametrize("submit_error", [
    TimeoutError(),
    ApiError("server error", status_code=500),
    ApiError("order not found", status_code=404),
])
async def test_cancel_ambiguous_response_reconciles_by_original_ref(
    tmp_path, fast_poll, submit_error,
):
    backend = backend_for(tmp_path)
    prior = read_order_state({
        "ref": "position-42", "contract": "LLG", "buyOrSell": True, "amount": 10,
        "requestPrice": 99, "limitOrStop": False, "good": 1,
    })
    backend._working_order = AsyncMock(return_value=prior)
    intent = await backend.prepare_cancel_order("position-42", "user request", 120)
    backend._client = SimpleNamespace(
        fxserver_url="https://fxserver.invalid", _auth_headers=AsyncMock(return_value={}),
        _request=AsyncMock(side_effect=submit_error),
    )
    backend._read_pending_order = AsyncMock(side_effect=ApiError("not ready", status_code=404))
    result = await backend.execute_cancel_order(intent.intent_id, intent.confirmation_token, True)
    assert result.state is ExecutionState.UNKNOWN
    assert result.reference == "position-42"
    assert result.last_check_error == "Read-back failed (HTTP 404)."
    backend._read_pending_order.assert_awaited_once_with("position-42")
    backend._read_pending_order = AsyncMock(return_value=(prior, "cancelledOrders"))
    result = await backend.refresh_execution_status(intent.intent_id)
    assert result.state is ExecutionState.EXECUTED
    assert result.confirmation_evidence == "CANCELLED_ORDER_RECORD"
    assert result.reconciled
    assert backend._client._request.await_count == 1
    assert await backend.refresh_execution_status(intent.intent_id) == result
    backend._read_pending_order.assert_awaited_once_with("position-42")


async def test_reference_confirmation_is_cached_without_read_back(tmp_path):
    backend = backend_for(tmp_path)
    intent = seed_execution(backend)
    intent.expires_at = 9_999_999_999
    backend._results.clear()
    backend._client = SimpleNamespace(
        get_positions=AsyncMock(return_value=[]),
        add_market_deal=AsyncMock(return_value="deal-42"),
    )
    backend._reconcile_market_deal = AsyncMock()
    backend._execution_positions = backend._client.get_positions
    result = await backend.execute_market_order("intent", "approval", True)
    assert result.state is ExecutionState.EXECUTED
    assert result.confirmation_evidence == "BACKEND_REFERENCE"
    assert result.last_checked_at_ms is not None
    assert result.reconciliation_attempts == 0
    assert result.next_safe_action == "NONE"
    assert await backend.refresh_execution_status("intent") == result
    backend._reconcile_market_deal.assert_not_awaited()


async def test_mcp_status_output_includes_reconciliation_guidance(tmp_path, fast_poll, monkeypatch):
    import trader_api_mcp.server as server_module

    backend = backend_for(tmp_path)
    seed_execution(backend)
    backend.start = AsyncMock()
    backend._reconcile_market_deal = AsyncMock(return_value=None)
    monkeypatch.setattr(server_module, "TraderBackend", lambda settings: backend)
    server = server_module.create_server(backend.settings)
    _, structured = await server._tool_manager.call_tool(
        "get_execution_status", {"intent_id": "intent"}, convert_result=True,
    )
    result = structured["result"]
    assert result["state"] == "UNKNOWN"
    assert result["confirmation_evidence"] == "NONE"
    assert result["next_safe_action"] == "CHECK_EXECUTION_STATUS"
    assert result["retry_after_seconds"] == 30
    assert result["last_checked_at_ms"] is not None
    assert result["reconciliation_attempts"] == 3


async def test_legacy_readback_cannot_adopt_late_unrelated_position(
    tmp_path, sdk_client, fast_poll,
):
    backend = backend_for(tmp_path)
    seed_execution(backend)
    backend._intents["intent"].position_refs_before_submission = None
    backend._client = sdk_client
    position_reads = 0

    async def request(method, url, **kwargs):
        nonlocal position_reads
        assert method == "GET"
        if url.endswith("/getPositionToday"):
            position_reads += 1
            positions = [] if position_reads == 1 else [trade_record("unrelated-position")]
            return httpx.Response(200, json={"positions": positions})
        if url.endswith("/getOrderToday"):
            return httpx.Response(200, json={})
        if url.endswith("/positionDetail"):
            return httpx.Response(200, json=trade_record("unrelated-position"))
        raise AssertionError(url)

    sdk_client._request = AsyncMock(side_effect=request)
    result = await backend.refresh_execution_status("intent")
    assert result.state is ExecutionState.UNKNOWN
    assert result.reference is None
    assert result.confirmation_evidence == "NONE"


@pytest.mark.parametrize("payload", [
    {"positions": [None]}, {"positions": ["not-a-record"]},
    {"positions": [trade_record("other-position"), None]},
    {"positions": [{"ref": None}]}, {"positions": [{"ref": {}}]},
    {"positions": [{"ref": True}]}, {"positions": None}, {}, [],
])
async def test_malformed_account_snapshot_cannot_confirm_liquidation(
    tmp_path, sdk_client, fast_poll, payload,
):
    backend = backend_for(tmp_path)
    seed_execution(backend, "liquidation")
    backend._client = sdk_client

    async def request(method, url, **kwargs):
        assert method == "GET"
        if url.endswith("/positionDetail"):
            raise ApiError("temporary missing detail", status_code=404)
        if url.endswith("/getPositionToday"):
            return httpx.Response(200, json=payload)
        raise AssertionError(url)

    sdk_client._request = AsyncMock(side_effect=request)
    result = await backend.refresh_execution_status("intent")
    assert result.state is ExecutionState.UNKNOWN
    assert result.confirmation_evidence == "NONE"
    assert result.last_check_error is not None
    restarted = backend_for(tmp_path)
    restarted._load_journal()
    assert restarted.execution_status("intent").state is ExecutionState.UNKNOWN


async def test_malformed_pre_submission_snapshot_blocks_write(tmp_path, sdk_client):
    backend = backend_for(tmp_path)
    intent = seed_execution(backend)
    intent.expires_at = 9_999_999_999
    backend._results.clear()
    backend._client = sdk_client

    async def request(method, url, **kwargs):
        if url.endswith("/getPositionToday"):
            return httpx.Response(200, json={"positions": [None]})
        if method == "POST":
            return httpx.Response(200, json={"dealRef": "should-not-execute"})
        raise AssertionError(url)

    sdk_client._request = AsyncMock(side_effect=request)
    with pytest.raises(ApiError):
        await backend.execute_market_order("intent", "approval", True)
    assert not any(call.args[0] == "POST" for call in sdk_client._request.await_args_list)
    assert backend.execution_status("intent") is None


@pytest.mark.parametrize("mismatch", ["contract", "amount", "side", "ambiguous", "malformed"])
async def test_legacy_id_match_needs_matching_trade_and_unique_reference(
    tmp_path, sdk_client, fast_poll, mismatch,
):
    backend = backend_for(tmp_path)
    seed_execution(backend)
    backend._intents["intent"].position_refs_before_submission = None
    backend._client = sdk_client
    candidate = trade_record("candidate", client_order_id=42)
    if mismatch == "contract":
        candidate["contractCode"] = "OTHER"
    elif mismatch == "amount":
        candidate["amount"] = 20
    elif mismatch == "side":
        candidate["buyOrSell"] = False
    elif mismatch == "malformed":
        candidate["ref"] = {}
    records = [candidate]
    if mismatch == "ambiguous":
        records.append(trade_record("second-candidate", client_order_id=42))

    async def request(method, url, **kwargs):
        assert method == "GET"
        if url.endswith("/getOrderToday"):
            return httpx.Response(200, json={"executedOrders": records})
        raise AssertionError(f"Unmatched legacy execution must not read positions: {url}")

    sdk_client._request = AsyncMock(side_effect=request)
    result = await backend.refresh_execution_status("intent")
    assert result.state is ExecutionState.UNKNOWN
    assert result.reference is None
    assert result.confirmation_evidence == "NONE"


@pytest.mark.parametrize("target_present", [False, True])
async def test_sdk_liquidation_needs_valid_snapshot_without_target(
    tmp_path, sdk_client, fast_poll, target_present,
):
    backend = backend_for(tmp_path)
    seed_execution(backend, "liquidation")
    backend._client = sdk_client

    async def request(method, url, **kwargs):
        assert method == "GET"
        if url.endswith("/positionDetail"):
            raise ApiError("temporary missing detail", status_code=404)
        if url.endswith("/getPositionToday"):
            return httpx.Response(200, json={
                "positions": [{"ref": "position-42"}] if target_present else [],
            })
        raise AssertionError(url)

    sdk_client._request = AsyncMock(side_effect=request)
    result = await backend.refresh_execution_status("intent")
    assert result.state is ExecutionState.UNKNOWN
    assert result.confirmation_evidence == "NONE"


@pytest.mark.parametrize("source", ["positions", "executedOrders"])
@pytest.mark.parametrize("invalid_record", [None, "not-a-record", {"ref": {}}, {"ref": True}])
async def test_market_readback_rejects_incomplete_snapshot(
    tmp_path, sdk_client, fast_poll, source, invalid_record,
):
    backend = backend_for(tmp_path)
    seed_execution(backend)
    backend._client = sdk_client
    candidate = trade_record("candidate", client_order_id=42)

    async def request(method, url, **kwargs):
        assert method == "GET"
        if url.endswith("/getOrderToday"):
            return httpx.Response(200, json=(
                {source: [candidate, invalid_record]} if source == "executedOrders" else {}
            ))
        if url.endswith("/getPositionToday"):
            return httpx.Response(200, json={"positions": [candidate, invalid_record]})
        if url.endswith("/positionDetail"):
            return httpx.Response(200, json=candidate)
        raise AssertionError(url)

    sdk_client._request = AsyncMock(side_effect=request)
    result = await backend.refresh_execution_status("intent")
    assert result.state is ExecutionState.UNKNOWN
    assert result.reference is None
    assert result.confirmation_evidence == "NONE"
    assert result.last_check_error is not None
    assert result.client_order_id == 42
    restarted = backend_for(tmp_path)
    restarted._load_journal()
    assert restarted.execution_status("intent") == result


@pytest.mark.parametrize("id_field", ["clientOrderId", "client_order_id"])
@pytest.mark.parametrize("returned_id", [None, 42, 99])
async def test_market_position_readback_respects_explicit_client_order_id(
    tmp_path, sdk_client, fast_poll, id_field, returned_id,
):
    backend = backend_for(tmp_path)
    seed_execution(backend)
    backend._client = sdk_client
    candidate = trade_record("candidate")
    if returned_id is not None:
        candidate[id_field] = returned_id

    async def request(method, url, **kwargs):
        assert method == "GET"
        if url.endswith("/getOrderToday"):
            return httpx.Response(200, json={})
        if url.endswith("/getPositionToday"):
            return httpx.Response(200, json={"positions": [candidate]})
        if url.endswith("/positionDetail"):
            return httpx.Response(200, json=candidate)
        raise AssertionError(url)

    sdk_client._request = AsyncMock(side_effect=request)
    result = await backend.refresh_execution_status("intent")
    if returned_id == 99:
        assert result.state is ExecutionState.UNKNOWN
        assert result.reference is None
        assert result.confirmation_evidence == "NONE"
        assert not any(call.args[1].endswith("/positionDetail")
                       for call in sdk_client._request.await_args_list)
    else:
        assert result.state is ExecutionState.EXECUTED
        assert result.reference == "candidate"
        assert result.confirmation_evidence == "MATCHED_ACCOUNT_POSITION"


@pytest.mark.parametrize("scenario", [
    "unique-own", "ambiguous", "preexisting", "detail-404", "ambiguous-orders",
])
async def test_market_readback_only_confirms_unique_new_position(
    tmp_path, sdk_client, fast_poll, scenario,
):
    backend = backend_for(tmp_path)
    seed_execution(backend)
    backend._client = sdk_client
    candidate = trade_record("candidate", client_order_id=42)
    positions = [candidate]
    orders = {}
    if scenario == "unique-own":
        positions.append(trade_record("other-deal", client_order_id=99))
    elif scenario == "ambiguous":
        positions.append(trade_record("second-candidate"))
    elif scenario == "preexisting":
        backend._intents["intent"].position_refs_before_submission = ("candidate",)
    elif scenario == "ambiguous-orders":
        orders = {"executedOrders": [
            candidate, trade_record("second-candidate", client_order_id=42),
        ]}

    async def request(method, url, **kwargs):
        assert method == "GET"
        if url.endswith("/getOrderToday"):
            return httpx.Response(200, json=orders)
        if url.endswith("/getPositionToday"):
            return httpx.Response(200, json={"positions": positions})
        if url.endswith("/positionDetail"):
            if scenario == "detail-404":
                raise ApiError("not ready", status_code=404)
            return httpx.Response(200, json=candidate)
        raise AssertionError(url)

    sdk_client._request = AsyncMock(side_effect=request)
    result = await backend.refresh_execution_status("intent")
    confirmed = scenario == "unique-own"
    assert result.state is (ExecutionState.EXECUTED if confirmed else ExecutionState.UNKNOWN)
    assert result.reference == ("candidate" if confirmed else None)
    assert result.confirmation_evidence == ("MATCHED_ACCOUNT_POSITION" if confirmed else "NONE")


@pytest.mark.parametrize("id_field", ["clientOrderId", "client_order_id"])
@pytest.mark.parametrize("order_group", ["workingOrders", "executedOrders", "cancelledOrders"])
async def test_market_fallback_preserves_foreign_order_identity(
    tmp_path, sdk_client, fast_poll, id_field, order_group,
):
    backend = backend_for(tmp_path)
    seed_execution(backend)
    backend._client = sdk_client
    foreign_order = trade_record("candidate")
    foreign_order[id_field] = 99

    async def request(method, url, **kwargs):
        assert method == "GET"
        if url.endswith("/getOrderToday"):
            return httpx.Response(200, json={order_group: [foreign_order]})
        if url.endswith("/getPositionToday"):
            return httpx.Response(200, json={"positions": [trade_record("candidate")]})
        if url.endswith("/positionDetail"):
            return httpx.Response(200, json=trade_record("candidate"))
        raise AssertionError(url)

    sdk_client._request = AsyncMock(side_effect=request)
    result = await backend.refresh_execution_status("intent")
    assert result.state is ExecutionState.UNKNOWN
    assert result.reference is None
    assert result.client_order_id == 42


def seed_second_market_execution(backend, *, state=ExecutionState.UNKNOWN, reference=None):
    original = backend._intents["intent"].intent
    intent = original.model_copy(update={"intent_id": "second"})
    backend._intents["second"] = _PendingIntent(
        intent=intent, client_order_id=43, position_refs_before_submission=(),
    )
    backend._bind_pending(backend._intents["second"])
    backend._results["second"] = ExecutionResult(
        intent_id="second", state=state, operation="market_order",
        client_order_id=43, reference=reference, message="Another submitted order.",
    )


@pytest.mark.parametrize("concurrent", [False, True])
async def test_competing_unknown_intents_cannot_share_heuristic_position(
    tmp_path, sdk_client, fast_poll, concurrent,
):
    backend = backend_for(tmp_path)
    seed_execution(backend)
    seed_second_market_execution(backend)
    backend._client = sdk_client

    async def request(method, url, **kwargs):
        assert method == "GET"
        await asyncio.sleep(0)
        if url.endswith("/getOrderToday"):
            return httpx.Response(200, json={})
        if url.endswith("/getPositionToday"):
            return httpx.Response(200, json={"positions": [trade_record("candidate")]})
        if url.endswith("/positionDetail"):
            return httpx.Response(200, json=trade_record("candidate"))
        raise AssertionError(url)

    sdk_client._request = AsyncMock(side_effect=request)
    if concurrent:
        results = await asyncio.gather(
            backend.refresh_execution_status("intent"), backend.refresh_execution_status("second"),
        )
    else:
        results = [await backend.refresh_execution_status(intent_id)
                   for intent_id in ("intent", "second")]
    assert all(result.state is ExecutionState.UNKNOWN for result in results)
    assert all(result.reference is None for result in results)
    restarted = backend_for(tmp_path)
    restarted._load_journal()
    assert all(restarted.execution_status(intent_id).state is ExecutionState.UNKNOWN
               for intent_id in ("intent", "second"))


@pytest.mark.parametrize("explicit_id", [False, True])
async def test_restarted_market_journal_cannot_reclaim_an_owned_reference(
    tmp_path, sdk_client, fast_poll, explicit_id,
):
    backend = backend_for(tmp_path)
    seed_execution(backend)
    seed_second_market_execution(backend, state=ExecutionState.EXECUTED, reference=" candidate ")
    backend._save_journal()
    restarted = backend_for(tmp_path)
    restarted._load_journal()
    restarted._client = sdk_client
    candidate = trade_record("candidate", client_order_id=42 if explicit_id else None)

    async def request(method, url, **kwargs):
        assert method == "GET"
        if url.endswith("/getOrderToday"):
            return httpx.Response(200, json={"executedOrders": [candidate]} if explicit_id else {})
        if url.endswith("/getPositionToday"):
            return httpx.Response(200, json={"positions": [candidate]})
        if url.endswith("/positionDetail"):
            return httpx.Response(200, json=candidate)
        raise AssertionError(url)

    sdk_client._request = AsyncMock(side_effect=request)
    result = await restarted.refresh_execution_status("intent")
    assert result.state is ExecutionState.UNKNOWN
    assert result.reference is None
    assert restarted.execution_status("second").reference == " candidate "


@pytest.mark.parametrize("reference_field", ["ref", "orderNo", "dealRef"])
async def test_market_baseline_and_readback_use_same_reference_normalization(
    tmp_path, sdk_client, fast_poll, reference_field,
):
    backend = backend_for(tmp_path)
    intent = seed_execution(backend)
    intent.expires_at = 9_999_999_999
    backend._results.clear()
    backend._client = sdk_client
    candidate = trade_record(" padded-ref ")
    candidate[reference_field] = candidate.pop("ref")

    async def request(method, url, **kwargs):
        if method == "POST":
            assert url.endswith("/addDeal")
            return httpx.Response(200, json={})
        if url.endswith("/getOrderToday"):
            return httpx.Response(200, json={})
        if url.endswith("/getPositionToday"):
            return httpx.Response(200, json={"positions": [candidate]})
        if url.endswith("/positionDetail"):
            return httpx.Response(200, json=candidate)
        raise AssertionError(url)

    sdk_client._request = AsyncMock(side_effect=request)
    result = await backend.execute_market_order("intent", "approval", True)
    assert backend._intents["intent"].position_refs_before_submission == ("padded-ref",)
    assert result.state is ExecutionState.UNKNOWN
    assert result.reference is None
    posts = [call for call in sdk_client._request.await_args_list if call.args[0] == "POST"]
    assert len(posts) == 1


async def test_id_correlated_parallel_market_executions_confirm_separate_positions(
    tmp_path, sdk_client, fast_poll,
):
    backend = backend_for(tmp_path)
    seed_execution(backend)
    seed_second_market_execution(backend)
    backend._client = sdk_client
    records = [trade_record("deal-42", client_order_id=42),
               trade_record("deal-43", client_order_id=43)]

    async def request(method, url, **kwargs):
        assert method == "GET"
        await asyncio.sleep(0)
        if url.endswith("/getOrderToday"):
            return httpx.Response(200, json={"executedOrders": records})
        if url.endswith("/positionDetail"):
            return httpx.Response(200, json=next(
                record for record in records if record["ref"] == kwargs["params"]["ref"]
            ))
        raise AssertionError(url)

    sdk_client._request = AsyncMock(side_effect=request)
    results = await asyncio.gather(
        backend.refresh_execution_status("intent"), backend.refresh_execution_status("second"),
    )
    assert all(result.state is ExecutionState.EXECUTED for result in results)
    assert [result.reference for result in results] == ["deal-42", "deal-43"]


@pytest.mark.parametrize("scenario", [
    "unsubmitted", "other-contract", "other-amount", "other-side", "rejected", "completed",
])
async def test_noncompeting_market_intents_do_not_block_unique_position(
    tmp_path, sdk_client, fast_poll, scenario,
):
    backend = backend_for(tmp_path)
    seed_execution(backend)
    seed_second_market_execution(backend)
    backend._client = sdk_client
    if scenario == "unsubmitted":
        backend._results.pop("second")
    elif scenario == "other-contract":
        backend._intents["second"].intent.contract = "OTHER"
    elif scenario == "other-amount":
        backend._intents["second"].intent.amount = 20
    elif scenario == "other-side":
        backend._intents["second"].intent.side = "SELL"
    elif scenario == "rejected":
        backend._results["second"].state = ExecutionState.REJECTED
    elif scenario == "completed":
        backend._results["second"].state = ExecutionState.EXECUTED
        backend._results["second"].reference = "different-deal"

    async def request(method, url, **kwargs):
        assert method == "GET"
        if url.endswith("/getOrderToday"):
            return httpx.Response(200, json={})
        if url.endswith("/getPositionToday"):
            return httpx.Response(200, json={"positions": [trade_record("candidate")]})
        if url.endswith("/positionDetail"):
            return httpx.Response(200, json=trade_record("candidate"))
        raise AssertionError(url)

    sdk_client._request = AsyncMock(side_effect=request)
    result = await backend.refresh_execution_status("intent")
    assert result.state is ExecutionState.EXECUTED
    assert result.reference == "candidate"


@pytest.mark.parametrize("change", ["claimed", "competing", "foreign-detail"])
async def test_market_identity_is_rechecked_after_awaited_detail(
    tmp_path, sdk_client, fast_poll, change,
):
    backend = backend_for(tmp_path)
    seed_execution(backend)
    backend._client = sdk_client

    async def request(method, url, **kwargs):
        assert method == "GET"
        if url.endswith("/getOrderToday"):
            return httpx.Response(200, json={})
        if url.endswith("/getPositionToday"):
            return httpx.Response(200, json={"positions": [trade_record("candidate")]})
        if url.endswith("/positionDetail"):
            await asyncio.sleep(0)
            if change == "claimed":
                seed_second_market_execution(
                    backend, state=ExecutionState.EXECUTED, reference="candidate",
                )
            elif change == "competing":
                seed_second_market_execution(backend)
            return httpx.Response(200, json=trade_record(
                "candidate", client_order_id=99 if change == "foreign-detail" else None,
            ))
        raise AssertionError(url)

    sdk_client._request = AsyncMock(side_effect=request)
    result = await backend.refresh_execution_status("intent")
    assert result.state is ExecutionState.UNKNOWN
    assert result.reference is None
