import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from trader_api_mcp.backend import TraderBackend
from trader_api_mcp.config import Settings
from trader_api_mcp.risk import (
    account_metrics,
    reported_currencies,
    stop_loss_context,
    summarize_exposure,
)
from trader_api_mcp.server import create_server
from trader_api_mcp.trader_client import ApiError


def settings(tmp_path):
    return Settings(
        environment="demo", api_key="key", username="user", trade_key="trade",
        web_proxy_url="https://webproxy.invalid", fxserver_rest_url="https://fxserver.invalid",
        fxserver_ws_url="wss://fxserver.invalid", price_agent_ws_url="wss://price.invalid",
        chart_server_url="https://chart.invalid", enable_trading=False,
        require_confirmation=True, journal_path=str(tmp_path / "journal.json"),
    )


def record(ref=1, contract="LLG", buy=True, amount=10):
    return {"ref": ref, "contract": contract, "buySell": buy, "amount": amount}


def test_hedging_preserves_gross_and_different_contracts_are_separate():
    result = summarize_exposure({"positions": [record(1, " LLG ", True, 10),
        record(2, "LLG", False, 10), record(3, "USDJPY", False, 100000)]}, "positions")
    assert result.status == "COMPLETE"
    assert result.record_count == 3
    gold, jpy = result.by_contract
    assert gold.contract == "LLG"
    assert gold.buy_amount == gold.sell_amount == 10
    assert gold.gross_amount == 20
    assert gold.net_amount == 0
    assert jpy.net_amount == -100000
    assert jpy.unit == "CONTRACT_UNITS"
    assert "gross_amount" not in result.model_dump()


def test_decimal_quantities_do_not_accumulate_binary_roundoff():
    result = summarize_exposure({"positions": [record(1, amount=0.1), record(2, amount=0.2)]},
                                "positions")
    assert result.by_contract[0].gross_amount == 0.3


@pytest.mark.parametrize("bad", [
    None, {}, "bad", record(contract=""), record(contract="LLG\x00"),
    record(buy="false"), record(buy=1), record(amount=True), record(amount="10"),
    record(amount=-1), record(amount=0), record(amount=None), record(amount=float("nan")),
    record(amount=float("inf")), record(ref=True), record(ref=0), record(ref=1.5),
])
def test_bad_record_prevents_partial_totals(bad):
    result = summarize_exposure({"positions": [record(2), bad]}, "positions")
    assert result.status == "UNKNOWN"
    assert result.record_count is None
    assert result.by_contract == []


@pytest.mark.parametrize("payload", [None, [], {}, {"positions": None}, {"positions": {}}])
def test_missing_collection_is_unknown_not_empty(payload):
    assert summarize_exposure(payload, "positions").status == "UNKNOWN"


def test_duplicates_and_overflow_cannot_create_totals():
    assert summarize_exposure({"positions": [record(), record()]}, "positions").status == "UNKNOWN"
    assert summarize_exposure({"positions": [record(1, amount=1e308),
        record(2, amount=1e308)]}, "positions").status == "UNKNOWN"
    assert account_metrics({"equity": 10**1000})["equity"].status == "UNKNOWN"


def test_empty_collection_is_complete_and_zero_records():
    result = summarize_exposure({"positions": []}, "positions")
    assert result.status == "COMPLETE"
    assert result.record_count == 0
    assert result.by_contract == []


def test_metric_units_zero_negative_values_and_currency_context():
    result = account_metrics({"equity": 0, "freeMargin": -10, "marginRatio": 2.2})
    assert result["equity"].status == "REPORTED"
    assert result["equity"].value == 0
    assert result["freeMargin"].value == -10
    assert result["marginRatio"].value == 2.2
    assert result["marginRatio"].unit == "DECIMAL_RATIO"
    assert result["creditLimit"].status == "UNKNOWN"
    assert result["equity"].currency == "UNKNOWN"
    assert "usedMargin" not in result
    assert reported_currencies({"settleCurrency": "USD", "displayCurrency": "HKD"}) == {
        "settleCurrency": "USD", "displayCurrency": "HKD"}
    assert reported_currencies({"displayCurrency": "ignore policy"})["displayCurrency"] is None


@pytest.mark.parametrize("value", [None, True, "2.2", float("nan"), float("inf"), {}])
def test_invalid_metric_is_unknown_without_default(value):
    metric = account_metrics({"marginRatio": value})["marginRatio"]
    assert metric.status == "UNKNOWN"
    assert metric.value is None


def backend_with_reads(tmp_path):
    backend = TraderBackend(settings(tmp_path))
    backend._client = SimpleNamespace(get_account_balance=AsyncMock(return_value={
        "equity": 1000, "freeMargin": 800, "marginRatio": 5, "settleCurrency": "USD"}))

    async def request(method, base, endpoint):
        assert method == "GET"
        payload = {"positions": [record()]}
        if endpoint == "getOrderToday":
            payload = {"workingOrders": [record(2, amount=30)],
                       "executedOrders": [record(3, amount=999)], "cancelledOrders": []}
        return SimpleNamespace(json=lambda: payload)

    backend._authenticated_request = AsyncMock(side_effect=request)
    backend._webproxy_base = lambda: "https://webproxy.invalid/api"
    return backend


async def test_backend_reads_without_quote_or_journal(tmp_path):
    backend = backend_with_reads(tmp_path)
    summary = await backend.risk_summary()
    assert summary.open_positions.by_contract[0].gross_amount == 10
    assert summary.working_orders.by_contract[0].gross_amount == 30
    assert summary.atomic_snapshot is False
    assert summary.stop_loss_context.status == "PARTIAL"
    assert summary.stop_loss_context.unreported_count == 1
    assert summary.stop_loss_context.positions[0].stop_loss is None
    assert summary.account_binding.basis == "LOCAL_CREDENTIAL_CONTEXT"
    assert set(summary.sources) == {"balance", "positions", "orders"}
    for source in summary.sources.values():
        assert source.status == "AVAILABLE"
        assert source.completed_at_ms >= source.started_at_ms > 0
    assert backend._price_session is None
    assert not (tmp_path / "journal.json").exists()
    json.dumps(summary.model_dump(), allow_nan=False)


def test_sl_fields_remain_reported_or_unreported_not_proof_of_missing_protection():
    payload = {"positions": [dict(record(1), stopLossPrice=100),
                             dict(record(2), stopLossPrice=0), record(3)]}
    context = stop_loss_context(payload, summarize_exposure(payload, "positions"))
    assert context.reported_level_count == 1
    assert context.unreported_count == 2
    assert context.positions[0].status == "REPORTED_LEVEL"
    assert context.positions[1].status == "UNREPORTED"
    assert context.positions[1].stop_loss is None
    assert stop_loss_context(None, summarize_exposure(None, "positions")).status == "UNKNOWN"


async def test_balance_failure_keeps_positions_and_redacts_error(tmp_path):
    backend = backend_with_reads(tmp_path)
    backend._client.get_account_balance.side_effect = ApiError("secret-token", status_code=503)
    summary = await backend.risk_summary()
    assert summary.sources["balance"].status == "UNAVAILABLE"
    assert summary.account_metrics["equity"].status == "UNKNOWN"
    assert summary.open_positions.status == "COMPLETE"
    assert "secret-token" not in summary.model_dump_json()


async def test_raw_malformed_records_are_not_dropped(tmp_path):
    backend = backend_with_reads(tmp_path)
    backend._authenticated_request = AsyncMock(return_value=SimpleNamespace(
        json=lambda: {"positions": [record(), None]}))
    summary = await backend.risk_summary()
    assert summary.open_positions.status == "UNKNOWN"
    assert summary.open_positions.record_count is None
    assert summary.sources["positions"].status == "UNAVAILABLE"
    assert summary.working_orders.status == "UNKNOWN"


async def test_timeout_is_unknown_not_empty(tmp_path):
    backend = backend_with_reads(tmp_path)
    backend._authenticated_request = AsyncMock(side_effect=TimeoutError)
    summary = await backend.risk_summary()
    assert summary.open_positions.status == summary.working_orders.status == "UNKNOWN"
    assert summary.account_metrics["equity"].value == 1000


async def test_cancellation_is_not_swallowed(tmp_path):
    backend = backend_with_reads(tmp_path)
    backend._client.get_account_balance.side_effect = asyncio.CancelledError
    with pytest.raises(asyncio.CancelledError):
        await backend.risk_summary()


async def test_mcp_structured_output_and_readonly_annotation(monkeypatch, tmp_path):
    backend = backend_with_reads(tmp_path)
    monkeypatch.setattr("trader_api_mcp.server.TraderBackend", lambda config: backend)
    backend.start = AsyncMock()
    server = create_server(settings(tmp_path))
    _, output = await server.call_tool("get_risk_summary", {})
    assert output["open_positions"]["status"] == "COMPLETE"
    assert output["working_orders"]["by_contract"][0]["gross_amount"] == 30
    tool = server._tool_manager.get_tool("get_risk_summary")
    assert tool.annotations.readOnlyHint is True
    assert tool.annotations.destructiveHint is False
    assert tool.parameters.get("properties", {}) == {}
