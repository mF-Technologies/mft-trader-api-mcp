import asyncio
import json
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from trader_api_mcp.approval import approval_signature, request_hash
from trader_api_mcp.backend import TraderBackend
from trader_api_mcp.config import Settings
from trader_api_mcp.models import AccountBinding, ExecutionResult, ExecutionState, Freshness, Quote
from trader_api_mcp.pending_orders import read_order_state

OPERATIONS = ("market_order", "pending_order", "liquidation", "edit_order", "cancel_order")


def backend_for(tmp_path):
    settings = Settings(
        environment="demo", api_key="test-private-key", username="test-account",
        trade_key="test-private-trade-key", web_proxy_url="https://webproxy.invalid",
        fxserver_rest_url="https://fxserver.invalid", fxserver_ws_url="wss://fxserver.invalid",
        price_agent_ws_url="wss://price.invalid", chart_server_url="https://chart.invalid",
        enable_trading=True, require_confirmation=True, journal_path=str(tmp_path / "journal.json"),
    )
    backend = TraderBackend(settings)
    backend._client = SimpleNamespace(
        add_market_deal=AsyncMock(return_value="deal-42"),
        liquidate_market_deal=AsyncMock(return_value="liq-43"),
        get_position_detail=AsyncMock(return_value={
            "ref": "deal-42", "contractCode": "LLG", "buyOrSell": True, "amount": 10,
        }),
        fxserver_url=settings.fxserver_rest_url,
    )
    backend.contract_settings = AsyncMock(return_value=[{
        "market": "LLG", "contractSize": 1, "minTradeLot": 1, "minLotIncrementUnit": 1,
    }])
    backend.latest_quote = AsyncMock(return_value=Quote(
        contract="LLG", bid=100, ask=100.5, price_tag_present=True,
        freshness=Freshness(status="FRESH"),
    ))
    backend._execution_positions = AsyncMock(return_value=[])
    backend._authenticated_request = AsyncMock(
        return_value=httpx.Response(200, json={"orderNo": "42"}),
    )
    original = read_order_state({
        "ref": "order-42", "contract": "LLG", "buyOrSell": True, "amount": 10,
        "requestPrice": 99, "limitOrStop": False, "good": 1,
    })
    backend._working_order = AsyncMock(return_value=original)

    async def observed_order(_reference):
        saved = next(reversed(backend._intents.values()))
        if saved.intent.operation == "edit_order":
            updated = original.model_copy(deep=True)
            updated.terms.update(price=98, amount=10, goodTill=1)
            updated.client_order_id = str(saved.client_order_id)
            return updated, "workingOrders"
        return original, "cancelledOrders"

    backend._read_pending_order = AsyncMock(side_effect=observed_order)
    backend._pending_order_state = AsyncMock(return_value=("42", "WORKING"))
    backend._reconcile_market_deal = AsyncMock(return_value="deal-42")
    backend._liquidation_read = AsyncMock(return_value={"liquidations": []})
    return backend


async def prepare(backend, operation):
    if operation == "market_order":
        return await backend.prepare_market_order("LLG", 10, "BUY", 120)
    if operation == "pending_order":
        return await backend.prepare_pending_order("LLG", 10, "BUY", "LIMIT", 99)
    if operation == "liquidation":
        return await backend.prepare_liquidation("deal-42", 10, 120)
    if operation == "edit_order":
        return await backend.prepare_edit_order(
            "order-42", 98, 10, 1, None, None, None, None, 120,
        )
    return await backend.prepare_cancel_order("order-42", "user request", 120)


async def execute(backend, intent, *, token=None, approved=True, operation=None):
    method = getattr(backend, f"execute_{operation or intent.operation}")
    return await method(intent.intent_id, token or intent.confirmation_token, approved)


def assert_no_submission(backend):
    backend._client.add_market_deal.assert_not_awaited()
    backend._client.liquidate_market_deal.assert_not_awaited()
    backend._authenticated_request.assert_not_awaited()


async def test_legacy_unsubmitted_approval_cannot_execute_but_journal_is_preserved(tmp_path):
    backend = backend_for(tmp_path)
    intent = await prepare(backend, "market_order")
    pending = backend._intents[intent.intent_id]
    pending.intent.account_binding = AccountBinding(
        environment="demo",
        fingerprint="365ff2e04bac20d2a96288ad175aad87a4678e3cbf997ea98871960c979dd82d",
    )
    pending.approval_signature = approval_signature(
        backend.settings, pending.intent, pending.client_order_id,
    )
    backend._save_journal()
    before = backend._journal_path.read_bytes()
    restarted = backend_for(tmp_path)
    restarted._load_journal()
    with pytest.raises(PermissionError, match="Legacy approval"):
        await execute(restarted, pending.intent)
    assert restarted._journal_path.read_bytes() == before
    assert_no_submission(restarted)


async def test_legacy_unknown_remains_recoverable_only_with_original_credentials(tmp_path):
    backend = backend_for(tmp_path)
    intent = await prepare(backend, "market_order")
    pending = backend._intents[intent.intent_id]
    pending.intent.account_binding = AccountBinding(
        environment="demo",
        fingerprint="365ff2e04bac20d2a96288ad175aad87a4678e3cbf997ea98871960c979dd82d",
    )
    pending.approval_signature = approval_signature(
        backend.settings, pending.intent, pending.client_order_id,
    )
    backend._store_result(intent.intent_id, ExecutionResult(
        intent_id=intent.intent_id, state=ExecutionState.UNKNOWN, operation="market_order",
        client_order_id=pending.client_order_id, reference="deal-42",
        message="Pending reconciliation.",
    ))
    restarted = backend_for(tmp_path)
    restarted._load_journal()
    result = restarted.execution_status(intent.intent_id)
    assert result is not None and result.state is ExecutionState.UNKNOWN
    assert result.next_safe_action != "MANUAL_REVIEW"
    with pytest.raises(ValueError, match="unresolved execution"):
        await restarted.prepare_position_protection("deal-42", 110, 90)
    wrong = TraderBackend(replace(backend.settings, api_key="other-key"))
    wrong._load_journal()
    result = wrong.execution_status(intent.intent_id)
    assert result is not None and result.next_safe_action == "MANUAL_REVIEW"
    result = await restarted.refresh_execution_status(intent.intent_id)
    assert result is not None and result.state is ExecutionState.EXECUTED
    assert result.intent_id == intent.intent_id
    assert result.client_order_id == pending.client_order_id
    assert_no_submission(restarted)


async def test_submission_is_durable_before_dispatch(tmp_path):
    backend = backend_for(tmp_path)
    intent = await prepare(backend, "market_order")
    backend._record_submission(backend._intents[intent.intent_id])

    recovered = backend_for(tmp_path)
    recovered._load_journal()
    assert recovered._results[intent.intent_id].state is ExecutionState.UNKNOWN
    assert recovered._results[intent.intent_id].client_order_id == (
        backend._intents[intent.intent_id].client_order_id
    )
    assert intent.intent_id in backend._submission_in_progress
    assert_no_submission(backend)


async def test_failed_submission_journal_save_does_not_dispatch(tmp_path, monkeypatch):
    backend = backend_for(tmp_path)
    intent = await prepare(backend, "market_order")

    def fail_save():
        raise OSError("journal unavailable")

    monkeypatch.setattr(backend._journal, "save", fail_save)
    with pytest.raises(OSError, match="journal unavailable"):
        await execute(backend, intent)

    assert_no_submission(backend)
    assert intent.intent_id not in backend._submission_in_progress
    assert backend._results[intent.intent_id].state is ExecutionState.UNKNOWN


@pytest.mark.parametrize("operation", OPERATIONS)
@pytest.mark.parametrize("change", ["disabled", "confirmation-disabled", "account-changed"])
async def test_dispatch_binding_revalidates_policy_and_account(tmp_path, operation, change):
    backend = backend_for(tmp_path)
    intent = await prepare(backend, operation)
    pending = backend._intents[intent.intent_id]
    if change == "disabled":
        backend.settings = replace(backend.settings, enable_trading=False)
    elif change == "confirmation-disabled":
        backend.settings = replace(backend.settings, require_confirmation=False)
    else:
        backend.settings = replace(backend.settings, username="another-account")

    with pytest.raises((PermissionError, ValueError)):
        backend._lifecycle.validate_dispatch_binding(pending)

    assert_no_submission(backend)


@pytest.mark.parametrize("operation", OPERATIONS)
async def test_preparation_binds_account_and_request_without_persisting_credentials(
    tmp_path, operation,
):
    backend = backend_for(tmp_path)
    intent = await prepare(backend, operation)
    pending = backend._intents[intent.intent_id]
    assert intent.account_binding.environment == "unverified"
    assert intent.account_binding.basis == "LOCAL_CREDENTIAL_CONTEXT"
    assert intent.request_hash == request_hash(intent, pending.client_order_id)
    assert pending.approval_signature
    assert_no_submission(backend)
    serialized = backend._journal_path.read_text()
    assert backend.settings.api_key not in serialized
    assert backend.settings.username not in serialized
    assert backend.settings.trade_key not in serialized


@pytest.mark.parametrize("operation", OPERATIONS)
async def test_approval_requires_exact_token_and_explicit_confirmation(tmp_path, operation):
    backend = backend_for(tmp_path)
    intent = await prepare(backend, operation)
    with pytest.raises(PermissionError):
        await execute(backend, intent, token="foreign-approval")
    with pytest.raises(PermissionError):
        await execute(backend, intent, approved=False)
    assert_no_submission(backend)


@pytest.mark.parametrize("operation", OPERATIONS)
async def test_intent_cannot_be_executed_by_another_operation(tmp_path, operation):
    backend = backend_for(tmp_path)
    intent = await prepare(backend, operation)
    other = OPERATIONS[(OPERATIONS.index(operation) + 1) % len(OPERATIONS)]
    with pytest.raises(ValueError):
        await execute(backend, intent, operation=other)
    assert_no_submission(backend)


@pytest.mark.parametrize("operation", OPERATIONS)
async def test_returned_summary_is_not_a_mutable_alias_to_the_approved_request(tmp_path, operation):
    backend = backend_for(tmp_path)
    intent = await prepare(backend, operation)
    stored = backend._intents[intent.intent_id].intent.model_dump()
    intent.amount = 1000
    intent.details["price"] = 1
    intent.account_binding.fingerprint = "0" * 64
    result = await execute(backend, intent)
    assert result.state is (
        ExecutionState.UNKNOWN if operation == "liquidation" else ExecutionState.EXECUTED
    )
    assert backend._intents[intent.intent_id].intent.model_dump() == stored
    if operation == "market_order":
        assert backend._client.add_market_deal.await_args.kwargs["amount"] == 10
    elif operation == "liquidation":
        assert backend._authenticated_request.await_args.kwargs["json"]["amount"] == 10
    else:
        body = backend._authenticated_request.await_args.kwargs["json"]
        assert body == ({**stored["details"], "clientOrderId": result.client_order_id}
                        if operation in {"pending_order", "edit_order"} else stored["details"])


@pytest.mark.parametrize(("operation", "field", "value"), [
    ("market_order", "contract", "OTHER"), ("market_order", "amount", 100),
    ("market_order", "side", "SELL"), ("market_order", "expires_at", 9_999_999_999),
    ("market_order", "confirmation_required", False),
    ("liquidation", "order_ref", "foreign-position"), ("liquidation", "amount", 100),
    ("edit_order", "details", {"orderNo": "foreign-order", "price": 1}),
    ("cancel_order", "details", {"orderNo": "foreign-order", "comment": "changed"}),
])
async def test_changed_stored_request_is_blocked_even_with_updated_public_hash(
    tmp_path, operation, field, value,
):
    backend = backend_for(tmp_path)
    intent = await prepare(backend, operation)
    pending = backend._intents[intent.intent_id]
    setattr(pending.intent, field, value)
    pending.intent.request_hash = request_hash(pending.intent, pending.client_order_id)
    with pytest.raises(PermissionError, match="request or approval has changed"):
        await execute(backend, intent)
    assert_no_submission(backend)


@pytest.mark.parametrize("operation", OPERATIONS)
async def test_journal_request_changes_are_detected_after_restart(tmp_path, operation):
    first = backend_for(tmp_path)
    intent = await prepare(first, operation)
    payload = json.loads(first._journal_path.read_text())
    payload["intents"][intent.intent_id]["intent"]["amount"] = 1000
    first._journal_path.write_text(json.dumps(payload))
    restarted = backend_for(tmp_path)
    restarted._load_journal()
    with pytest.raises(PermissionError):
        await execute(restarted, intent)
    assert_no_submission(restarted)


@pytest.mark.parametrize(("field", "value"), [
    ("api_key", "another-private-key"), ("username", "another-account"),
    ("trade_key", "another-trade-key"), ("web_proxy_url", "https://other-webproxy.invalid"),
    ("fxserver_rest_url", "https://other-fxserver.invalid"),
    ("fxserver_ws_url", "wss://other-fxserver.invalid"),
    ("price_agent_ws_url", "wss://other-price.invalid"),
    ("chart_server_url", "https://other-chart.invalid"),
])
@pytest.mark.parametrize("state", [None, ExecutionState.UNKNOWN, ExecutionState.EXECUTED])
async def test_changed_account_config_blocks_write_and_reconciliation_without_changing_journal(
    tmp_path, field, value, state,
):
    first = backend_for(tmp_path)
    intent = await prepare(first, "market_order")
    if state is not None:
        first._store_result(intent.intent_id, ExecutionResult(
            intent_id=intent.intent_id, state=state, operation="market_order",
            client_order_id=first._intents[intent.intent_id].client_order_id,
            reference="deal-42" if state is ExecutionState.EXECUTED else None, message="Recorded.",
        ))
    original_journal = first._journal_path.read_bytes()
    settings = replace(first.settings, **{field: value}, enable_trading=field != "environment")
    restarted = TraderBackend(settings)
    restarted._client = first._client
    restarted._reconcile_market_deal = AsyncMock(return_value="wrong-account-deal")
    restarted._load_journal()
    with pytest.raises((PermissionError, ValueError)):
        await execute(restarted, intent)
    result = await restarted.refresh_execution_status(intent.intent_id)
    if state is None:
        assert result is None
    else:
        assert result.state is ExecutionState.UNKNOWN
        assert result.reference is None
        assert result.next_safe_action == "MANUAL_REVIEW"
        assert result.last_checked_at_ms is None
    restarted._reconcile_market_deal.assert_not_awaited()
    assert_no_submission(first)
    assert first._journal_path.read_bytes() == original_journal


@pytest.mark.parametrize("operation", OPERATIONS)
async def test_disabling_trading_blocks_cached_execution_results(tmp_path, operation):
    backend = backend_for(tmp_path)
    intent = await prepare(backend, operation)
    await execute(backend, intent)
    backend.settings = replace(backend.settings, enable_trading=False)
    with pytest.raises(PermissionError, match="disabled"):
        await execute(backend, intent)


@pytest.mark.parametrize("field", ["client_order_id", "confirmation_token", "approval_signature"])
async def test_approval_cannot_be_rebound_to_another_id_or_token(tmp_path, field):
    backend = backend_for(tmp_path)
    intent = await prepare(backend, "market_order")
    pending = backend._intents[intent.intent_id]
    if field == "client_order_id":
        pending.client_order_id += 1
    elif field == "confirmation_token":
        pending.intent.confirmation_token = "changed-token"
    else:
        pending.approval_signature = "0" * 64
    with pytest.raises(PermissionError):
        await execute(backend, intent, token=pending.intent.confirmation_token)
    assert_no_submission(backend)


async def test_changes_during_pre_submission_read_cannot_be_laundered_into_approval(tmp_path):
    backend = backend_for(tmp_path)
    intent = await prepare(backend, "market_order")

    async def snapshot():
        backend._intents[intent.intent_id].intent.amount = 1000
        return []

    backend._execution_positions = AsyncMock(side_effect=snapshot)
    with pytest.raises(PermissionError):
        await execute(backend, intent)
    assert_no_submission(backend)
    assert intent.intent_id not in backend._results


@pytest.mark.parametrize("change", ["disabled", "confirmation-disabled", "account-changed"])
async def test_last_write_gate_rechecks_configuration_after_awaited_snapshot(tmp_path, change):
    backend = backend_for(tmp_path)
    intent = await prepare(backend, "market_order")

    async def snapshot():
        if change == "disabled":
            backend.settings = replace(backend.settings, enable_trading=False)
        elif change == "confirmation-disabled":
            backend.settings = replace(backend.settings, require_confirmation=False)
        else:
            backend.settings = replace(backend.settings, username="another-account")
        return []

    backend._execution_positions = AsyncMock(side_effect=snapshot)
    with pytest.raises((PermissionError, ValueError)):
        await execute(backend, intent)
    assert_no_submission(backend)
    assert intent.intent_id not in backend._results


async def test_account_change_during_reconciliation_returns_unknown_not_confirmation(tmp_path):
    backend = backend_for(tmp_path)
    intent = await prepare(backend, "market_order")
    backend._record_submission(backend._intents[intent.intent_id])
    backend._submission_in_progress.discard(intent.intent_id)
    original_journal = backend._journal_path.read_bytes()

    async def read(pending):
        backend.settings = replace(backend.settings, username="another-account")
        return "foreign-deal"

    backend._reconcile_market_deal = AsyncMock(side_effect=read)
    result = await backend.refresh_execution_status(intent.intent_id)
    assert result.state is ExecutionState.UNKNOWN
    assert result.reference is None
    assert result.next_safe_action == "MANUAL_REVIEW"
    assert result.confirmation_evidence == "NONE"
    assert result.reconciliation_attempts == 1
    assert backend._journal_path.read_bytes() == original_journal
    assert_no_submission(backend)


async def test_journal_alias_cannot_reuse_approval_under_another_intent_id(tmp_path):
    backend = backend_for(tmp_path)
    intent = await prepare(backend, "market_order")
    payload = json.loads(backend._journal_path.read_text())
    payload["intents"]["alias"] = payload["intents"].pop(intent.intent_id)
    backend._journal_path.write_text(json.dumps(payload))
    restarted = backend_for(tmp_path)
    restarted._load_journal()
    with pytest.raises(PermissionError, match="identity"):
        await restarted.execute_market_order("alias", intent.confirmation_token, True)
    assert_no_submission(restarted)


@pytest.mark.parametrize("operation", OPERATIONS)
async def test_expired_approval_cannot_submit(tmp_path, monkeypatch, operation):
    backend = backend_for(tmp_path)
    intent = await prepare(backend, operation)
    monkeypatch.setattr("trader_api_mcp.backend.time.time", lambda: intent.expires_at + 1)
    with pytest.raises(ValueError, match="expired"):
        await execute(backend, intent)
    assert_no_submission(backend)


@pytest.mark.parametrize("operation", OPERATIONS)
async def test_duplicate_execution_after_restart_requires_approval_but_never_resubmits(
    tmp_path, operation,
):
    backend = backend_for(tmp_path)
    intent = await prepare(backend, operation)
    result = await execute(backend, intent)
    backend._client.add_market_deal.reset_mock()
    backend._client.liquidate_market_deal.reset_mock()
    backend._authenticated_request.reset_mock()
    restarted = backend_for(tmp_path)
    restarted._load_journal()
    assert await execute(restarted, intent) == result
    with pytest.raises(PermissionError):
        await execute(restarted, intent, token="wrong-token")
    with pytest.raises(PermissionError):
        await execute(restarted, intent, approved=False)
    assert_no_submission(restarted)


@pytest.mark.parametrize("operation", OPERATIONS)
async def test_concurrent_execute_calls_submit_once(tmp_path, operation):
    backend = backend_for(tmp_path)
    intent = await prepare(backend, operation)
    results = await asyncio.gather(execute(backend, intent), execute(backend, intent))
    if operation == "liquidation":
        assert all(result.state is ExecutionState.UNKNOWN for result in results)
    else:
        assert any(result.state is ExecutionState.EXECUTED for result in results)
    count = (backend._client.add_market_deal.await_count
             + backend._client.liquidate_market_deal.await_count
             + backend._authenticated_request.await_count)
    assert count == 1


async def test_unbound_legacy_journal_requires_manual_review_and_is_preserved(tmp_path):
    first = backend_for(tmp_path)
    intent = await prepare(first, "market_order")
    first._record_submission(first._intents[intent.intent_id])
    payload = json.loads(first._journal_path.read_text())
    record = payload["intents"][intent.intent_id]
    record.pop("approval_signature")
    record["intent"].pop("account_binding")
    record["intent"].pop("request_hash")
    first._journal_path.write_text(json.dumps(payload))
    original_journal = first._journal_path.read_bytes()
    restarted = backend_for(tmp_path)
    restarted._load_journal()
    result = await restarted.refresh_execution_status(intent.intent_id)
    assert result.state is ExecutionState.UNKNOWN
    assert result.next_safe_action == "MANUAL_REVIEW"
    restarted._reconcile_market_deal.assert_not_awaited()
    with pytest.raises(PermissionError):
        await execute(restarted, intent)
    assert_no_submission(restarted)
    assert first._journal_path.read_bytes() == original_journal
