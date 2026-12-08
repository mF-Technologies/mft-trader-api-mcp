import asyncio
import json
from copy import deepcopy
from unittest.mock import AsyncMock

import pytest
from pydantic import ValidationError
from test_risk_summary import backend_with_reads, settings

from trader_api_mcp.models import Freshness, Quote
from trader_api_mcp.risk import summarize_exposure
from trader_api_mcp.risk_estimates import (
    TradeRiskEstimate,
    TradeRiskRequest,
    calculate_trade_risk,
)
from trader_api_mcp.server import create_server
from trader_api_mcp.trader_client import ApiError

NOW = 1_000_000


def contract(**changes):
    return dict(
        market="USDJPY",
        category=0,
        baseCurr="USD",
        counterCurr="JPY",
        enabled=True,
        tradable=True,
        contractSize=100000,
        minTradeLot=0.01,
        minLotIncrementUnit=0.01,
        maxLotPerTrade=10,
        maxOrderLot=10,
        tradeLimitLot=10,
        maxNetOpenPositionLot=10,
        **changes,
    )


def quote(**changes):
    return Quote(
        contract="USDJPY",
        bid=115,
        ask=115.05,
        price_tag_present=True,
        freshness=Freshness(
            status="FRESH",
            timestamp_ms=NOW - 1000,
            timestamp_basis="LOCAL_RECEIVE_TIME",
            max_age_seconds=30,
        ),
    ).model_copy(update=changes)


async def estimate(tmp_path, *, record=None, price=None, portfolio_change=None, **request):
    backend = backend_with_reads(tmp_path)
    portfolio = await backend.risk_summary()
    if portfolio_change:
        portfolio_change(portfolio)
    result = TradeRiskEstimate(
        request=TradeRiskRequest(contract="USDJPY", side="BUY", stop_loss=114.45, **request),
        account_binding=portfolio.account_binding,
        price_basis="ASK",
        quote=price or quote(),
    )
    return calculate_trade_risk(result, [record or contract()], portfolio, now_ms=NOW)


async def test_independent_usdjpy_example_and_budget_in_quote_currency(tmp_path):
    # 10,000 USD * (115.05 - 114.45) = 6,000 JPY, with no USD conversion.
    result = await estimate(tmp_path, amount=10000, risk_budget=6000, budget_currency="JPY")
    assert result.loss_at_stop.value == 6000
    assert result.loss_at_stop.currency == "JPY"
    assert result.budget_amount.value == 10000
    assert result.budget_loss_at_stop.value == 6000
    assert result.budget_amount.unit == "CONTRACT_UNITS"
    assert result.entry_price == 115.05
    assert not (tmp_path / "journal.json").exists()
    json.dumps(result.model_dump(), allow_nan=False)


async def test_independent_sell_example_and_non_integral_budget_rounds_down(tmp_path):
    backend = backend_with_reads(tmp_path)
    portfolio = await backend.risk_summary()
    result = TradeRiskEstimate(
        request=TradeRiskRequest(
            contract="EUR",
            side="SELL",
            stop_loss=0.9529,
            amount=10000,
            risk_budget=12.1,
            budget_currency="USD",
        ),
        account_binding=portfolio.account_binding,
        price_basis="BID",
        quote=quote(contract="EUR", bid=0.9517, ask=0.9522),
    )
    record = contract()
    record.update(market="EUR", baseCurr="EUR", counterCurr="USD")
    result = calculate_trade_risk(result, [record], portfolio, now_ms=NOW)
    assert result.loss_at_stop.value == 12
    assert result.budget_amount.value == 10000
    assert result.budget_loss_at_stop.value == 12


async def test_gross_hedged_positions_and_pending_quantities_limit_sizing(tmp_path):
    record = contract()
    record.update(maxLotPerTrade=0.3, maxNetOpenPositionLot=1)

    def positions(portfolio):
        portfolio.open_positions = summarize_exposure(
            {
                "positions": [
                    dict(ref=1, contract="USDJPY", buySell=True, amount=40000),
                    dict(ref=2, contract="USDJPY", buySell=False, amount=20000),
                ]
            },
            "positions",
        )
        portfolio.working_orders = summarize_exposure(
            {
                "workingOrders": [
                    dict(ref=3, contract="USDJPY", buySell=False, amount=30000),
                ]
            },
            "workingOrders",
        )

    result = await estimate(
        tmp_path,
        record=record,
        portfolio_change=positions,
        risk_budget=100000,
        budget_currency="JPY",
    )
    assert result.budget_amount.value == 10000
    assert result.quantity_caps["gross_remaining_headroom"] == 10000


@pytest.mark.parametrize(
    "field,value",
    [
        ("category", 1),
        ("category", False),
        ("baseCurr", None),
        ("counterCurr", "???"),
        ("counterCurr", "USD"),
        ("enabled", False),
        ("tradable", None),
        ("contractSize", 0),
        ("minTradeLot", "0.01"),
        ("minLotIncrementUnit", float("inf")),
    ],
)
async def test_missing_or_unsupported_contract_inputs_do_not_produce_money(tmp_path, field, value):
    record = contract()
    record[field] = value
    result = await estimate(
        tmp_path, record=record, amount=10000, risk_budget=6000, budget_currency="JPY"
    )
    assert result.loss_at_stop.status == result.budget_amount.status == "UNAVAILABLE"
    assert result.loss_at_stop.value is result.budget_amount.value is None


@pytest.mark.parametrize(
    "field",
    [
        "maxLotPerTrade",
        "maxOrderLot",
        "tradeLimitLot",
        "maxNetOpenPositionLot",
    ],
)
@pytest.mark.parametrize("value", [None, 0, -1, "10", True])
async def test_sizing_never_interprets_missing_or_sentinel_cap_as_unlimited(tmp_path, field, value):
    record = contract()
    record[field] = value
    result = await estimate(
        tmp_path, record=record, amount=10000, risk_budget=6000, budget_currency="JPY"
    )
    assert result.budget_amount.status == "UNAVAILABLE"
    assert result.budget_amount.value is None


async def test_conversion_and_unknown_portfolio_do_not_erase_independent_price_loss(tmp_path):
    result = await estimate(tmp_path, amount=10000, risk_budget=100, budget_currency="USD")
    assert result.loss_at_stop.value == 6000
    assert result.budget_amount.value is None
    assert "conversion" in result.budget_amount.reason
    result = await estimate(
        tmp_path,
        amount=10000,
        risk_budget=6000,
        budget_currency="JPY",
        portfolio_change=lambda item: setattr(item.open_positions, "status", "UNKNOWN"),
    )
    assert result.loss_at_stop.value == 6000
    assert result.budget_amount.value is None


@pytest.mark.parametrize("amount", [1, 1001, 1000001])
async def test_invalid_requested_quantity_has_no_available_loss(tmp_path, amount):
    result = await estimate(tmp_path, amount=amount)
    assert result.loss_at_stop.value is None


async def test_below_minimum_budget_is_unavailable_not_zero_risk(tmp_path):
    result = await estimate(tmp_path, risk_budget=1, budget_currency="JPY")
    assert result.budget_amount.value is result.budget_loss_at_stop.value is None
    assert "minimum" in result.budget_amount.reason


async def test_overflow_and_invalid_quote_never_escape_as_json_infinity(tmp_path):
    record = contract()
    record["maxLotPerTrade"] = 1e308
    result = await estimate(tmp_path, record=record, risk_budget=6000, budget_currency="JPY")
    assert result.budget_amount.value is None
    json.dumps(result.model_dump(), allow_nan=False)
    result = await estimate(tmp_path, price=quote(ask=float("nan")), amount=10000)
    assert result.loss_at_stop.value is None
    json.dumps(result.model_dump(), allow_nan=False)


@pytest.mark.parametrize(
    "price",
    [
        quote(contract="EUR"),
        quote(bid=116),
        quote(ask=float("nan")),
        quote(freshness=Freshness(status="STALE")),
        quote(freshness=Freshness(status="FRESH")),
        quote(
            freshness=Freshness(
                status="FRESH",
                timestamp_ms=NOW - 31000,
                timestamp_basis="LOCAL_RECEIVE_TIME",
                max_age_seconds=30,
            )
        ),
        quote(
            freshness=Freshness(
                status="FRESH",
                timestamp_ms=NOW + 1,
                timestamp_basis="LOCAL_RECEIVE_TIME",
                max_age_seconds=30,
            )
        ),
    ],
)
async def test_quote_and_post_read_freshness_gates(tmp_path, price):
    result = await estimate(tmp_path, amount=10000, price=price)
    assert result.loss_at_stop.value is None


async def test_stop_inside_spread_is_not_a_valid_scenario(tmp_path):
    result = await estimate(tmp_path, amount=10000, price=quote(bid=114.4))
    assert result.loss_at_stop.value is None
    assert "below bid" in result.loss_at_stop.reason


@pytest.mark.parametrize(
    "changes",
    [
        {"amount": True},
        {"amount": "10000"},
        {"amount": float("nan")},
        {"stop_loss": 0},
        {"risk_budget": 10},
        {"budget_currency": "USD"},
        {"extra": 1},
        {},
    ],
)
def test_schema_rejects_ambiguous_requests(changes):
    request = {"contract": "USDJPY", "side": "BUY", "stop_loss": 114.45, **changes}
    if "stop_loss" in changes:
        request["amount"] = 10000
    with pytest.raises(ValidationError):
        TradeRiskRequest.model_validate(request)


async def test_public_tool_backend_failures_and_no_mutations(tmp_path, monkeypatch):
    backend = backend_with_reads(tmp_path)
    backend.start = AsyncMock()
    backend.contract_settings = AsyncMock(return_value=[contract()])
    backend.latest_quote = AsyncMock(return_value=quote())
    monkeypatch.setattr("trader_api_mcp.backend.time.time", lambda: NOW / 1000)
    monkeypatch.setattr("trader_api_mcp.server.TraderBackend", lambda _: backend)
    server = create_server(settings(tmp_path))
    request = dict(contract="USDJPY", side="BUY", stop_loss=114.45, amount=10000)
    _, payload = await server.call_tool("estimate_trade_risk", {"request": request})
    assert payload["loss_at_stop"]["value"] == 6000
    assert payload["sources"]["quote"]["status"] == "AVAILABLE"
    assert server._tool_manager.get_tool("estimate_trade_risk").annotations.readOnlyHint
    backend._authenticated_request.assert_not_awaited()
    assert not (tmp_path / "journal.json").exists()
    backend.contract_settings.side_effect = ApiError("secret URL and token")
    _, payload = await server.call_tool("estimate_trade_risk", {"request": request})
    assert payload["loss_at_stop"]["value"] is None
    assert "secret URL" not in json.dumps(payload)
    backend.contract_settings.side_effect = asyncio.CancelledError
    with pytest.raises(asyncio.CancelledError):
        await backend.estimate_trade_risk(TradeRiskRequest(**request))


async def test_duplicate_or_wrong_contract_record_and_binding_cannot_size(tmp_path):
    backend = backend_with_reads(tmp_path)
    portfolio = await backend.risk_summary()
    request = TradeRiskRequest(
        contract="USDJPY", side="BUY", stop_loss=114.45, risk_budget=6000, budget_currency="JPY"
    )
    for records in ([], [contract(), contract()]):
        result = TradeRiskEstimate(
            request=request,
            account_binding=portfolio.account_binding,
            quote=quote(),
            price_basis="ASK",
        )
        result = calculate_trade_risk(result, records, portfolio, now_ms=NOW)
        assert result.budget_amount.value is None
    result = TradeRiskEstimate(
        request=request, account_binding=portfolio.account_binding, quote=quote(), price_basis="ASK"
    )
    changed = deepcopy(portfolio)
    changed.account_binding.fingerprint = "f" * 64
    assert (
        calculate_trade_risk(result, [contract()], changed, now_ms=NOW).budget_amount.value is None
    )
