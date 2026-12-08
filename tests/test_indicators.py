from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from pydantic import ValidationError
from test_market_data import settings

from trader_api_mcp.backend import TraderBackend
from trader_api_mcp.indicators import AnalysisRequest
from trader_api_mcp.market_data import assess_bars
from trader_api_mcp.trader_client import ApiError


def candles(closes, *, step=60):
    return [
        dict(time_ms=i * step * 1000, open=value, high=value + 1, low=value - 1, close=value)
        for i, value in enumerate(closes)
    ]


async def analyze(tmp_path, monkeypatch, bars, *, now=None, **overrides):
    import trader_api_mcp.server as server_module

    request = {
        "contract": "USDJPY",
        "count": len(bars),
        "output_count": 50,
        "indicators": [{"kind": kind, "period": 3} for kind in ("RSI", "SMA", "EMA")],
        **overrides,
    }
    now = len(bars) * 60 if now is None else now
    backend = TraderBackend(settings(tmp_path))
    backend.start = AsyncMock()
    backend.historical_bars = AsyncMock(
        return_value=assess_bars(
            request["contract"],
            request.get("period_type", 1),
            request["count"],
            bars,
            now=now,
            grace_seconds=30,
        )
    )
    monkeypatch.setattr(server_module, "TraderBackend", lambda _: backend)
    server = server_module.create_server(settings(tmp_path))
    _, payload = await server.call_tool("analyze_indicators", {"requests": [request]})
    return payload["results"][0], backend


async def test_fixed_wilder_sma_and_ema_fixtures_through_public_tool(tmp_path, monkeypatch):
    result, backend = await analyze(tmp_path, monkeypatch, candles([10, 12, 11, 14, 13, 15]))
    assert result["status"] == "READY"
    expected = [
        [None, None, None, 83.33333333333333, 66.66666666666667, 79.16666666666667],
        [None, None, 11, 37 / 3, 38 / 3, 14],
        [None, None, 11, 12.5, 12.75, 13.875],
    ]
    for indicator, values in zip(result["indicators"], expected, strict=True):
        assert [point["value"] for point in indicator["points"]] == pytest.approx(values)
        assert [point["time_ms"] for point in indicator["points"]] == list(range(0, 360000, 60000))
    assert result["indicators"][0]["current_condition"] == "OVERBOUGHT"
    assert result["first_input_time_ms"] == 0
    assert result["last_completed_time_ms"] == 300000
    assert result["request"]["rsi_oversold"] == 30
    assert result["source"] == "CHART_SERVER"
    backend.historical_bars.assert_awaited_once_with("USDJPY", 1, 6)


@pytest.mark.parametrize(
    ("closes", "expected"), [([1, 1, 1, 1], 100), ([4, 3, 2, 1], 0), ([1, 2, 3, 4], 100)]
)
async def test_rsi_zero_loss_and_gain_conventions(tmp_path, monkeypatch, closes, expected):
    result, _ = await analyze(tmp_path, monkeypatch, candles(closes))
    assert result["indicators"][0]["points"][-1]["value"] == expected


@pytest.mark.parametrize("kind", ["SMA", "EMA"])
async def test_crossovers_require_two_completed_values(tmp_path, monkeypatch, kind):
    result, _ = await analyze(
        tmp_path,
        monkeypatch,
        candles([3, 2, 1, 5]),
        indicators=[{"kind": kind, "period": n} for n in (2, 3)],
        output_count=1,
    )
    assert result["crossovers"] == [
        {
            "kind": kind,
            "fast_period": 2,
            "slow_period": 3,
            "time_ms": 180000,
            "direction": "CROSS_ABOVE",
        }
    ]
    result, _ = await analyze(
        tmp_path,
        monkeypatch,
        candles([3, 2, 1]),
        indicators=[{"kind": kind, "period": n} for n in (2, 3)],
    )
    assert result["status"] == "LIMITED"
    assert result["current_conditions_available"] is False
    assert result["crossovers"] == []
    assert result["issues"] == [f"CROSSOVER_WARMUP:{kind}:2:3"]


async def test_exact_indicator_warmup_and_short_lookback(tmp_path, monkeypatch):
    result, _ = await analyze(tmp_path, monkeypatch, candles([1, 2, 3]), count=10)
    assert result["status"] == "LIMITED"
    assert result["indicators"][0]["missing_warmup_bars"] == 1
    assert result["indicators"][0]["first_value_time_ms"] is None
    assert result["indicators"][0]["points"][-1]["value"] is None
    assert result["indicators"][1]["missing_warmup_bars"] == 0
    assert result["indicators"][1]["first_value_time_ms"] == 120000
    assert "INCOMPLETE_LOOKBACK" in result["issues"]
    assert all(item["current_condition"] is None for item in result["indicators"])


@pytest.mark.parametrize("failure", ["incomplete", "ohlc", "nonfinite", "duplicate", "monthly"])
async def test_unverified_candles_never_produce_values(tmp_path, monkeypatch, failure):
    bars = candles([1, 2, 3, 4])
    overrides = {}
    if failure == "ohlc":
        bars[1]["high"] = -1
    elif failure == "nonfinite":
        bars[1]["close"] = float("nan")
    elif failure == "duplicate":
        bars[1]["time_ms"] = bars[0]["time_ms"]
    elif failure == "monthly":
        overrides["period_type"] = 5
    result, _ = await analyze(
        tmp_path, monkeypatch, bars, now=239 if failure == "incomplete" else 240, **overrides
    )
    assert result["status"] == "UNAVAILABLE"
    assert result["indicators"] == []
    assert result["crossovers"] == []
    assert result["current_conditions_available"] is False
    assert result["issues"]


@pytest.mark.parametrize("case", ["gap", "stale", "offset"])
async def test_historical_values_retained_without_current_conditions(tmp_path, monkeypatch, case):
    bars = candles([1, 2, 3, 4, 5], step=120 if case == "gap" else 60)
    result, backend = await analyze(
        tmp_path,
        monkeypatch,
        bars,
        now=540 if case == "gap" else 1000 if case == "stale" else 300,
        count=4 if case == "offset" else 5,
        offset=1 if case == "offset" else 0,
    )
    assert result["status"] == "LIMITED"
    assert result["indicators"][0]["points"][-1]["value"] == 100
    assert result["indicators"][0]["current_condition"] is None
    assert result["crossovers"] == []
    assert result["current_conditions_available"] is False
    if case == "offset":
        assert result["last_completed_time_ms"] == 180000
        assert result["freshness"]["timestamp_ms"] == 240000
        backend.historical_bars.assert_awaited_once_with("USDJPY", 1, 5)


async def test_pages_and_partial_batch_failure_do_not_invent_history(tmp_path):
    backend = TraderBackend(settings(tmp_path))
    backend.historical_bars = AsyncMock(
        side_effect=[
            ApiError("private server URL and credential must not escape"),
            assess_bars("USDJPY", 1, 5, candles([1, 2, 3, 4, 5]), now=300, grace_seconds=30),
        ]
    )
    requests = [
        AnalysisRequest(contract="EUR", count=5),
        AnalysisRequest(
            contract="USDJPY", count=3, offset=2, indicators=[{"kind": "SMA", "period": 2}]
        ),
    ]
    result = await backend.analyze_indicators(requests)
    assert result.results[0].status == "ERROR"
    assert result.results[0].issues == ["HISTORY_SOURCE_UNAVAILABLE"]
    page = result.results[1]
    assert page.first_input_time_ms == 0
    assert page.last_completed_time_ms == 120000
    assert page.next_offset == 5
    assert page.available_count == 3
    assert "private server" not in result.model_dump_json()
    backend.historical_bars.assert_any_await("USDJPY", 1, 5)


async def test_empty_page_and_maximum_response_bounds(tmp_path, monkeypatch):
    result, _ = await analyze(tmp_path, monkeypatch, candles([1, 2]), count=10, offset=10)
    assert result["status"] == "UNAVAILABLE"
    assert result["available_count"] == 0
    assert result["next_offset"] is None
    result, _ = await analyze(tmp_path, monkeypatch, candles(list(range(1, 1001))), output_count=50)
    assert result["next_offset"] is None
    assert all(len(item["points"]) == 50 for item in result["indicators"])
    result, _ = await analyze(tmp_path, monkeypatch, candles(list(range(1, 601))))
    assert result["next_offset"] == 600
    assert result["next_count"] == 400


async def test_nonfinite_calculation_cannot_escape_as_values(tmp_path, monkeypatch):
    result, _ = await analyze(tmp_path, monkeypatch, candles([1e308] * 4))
    assert result["status"] == "ERROR"
    assert result["issues"] == ["NONFINITE_CALCULATION"]
    assert result["indicators"] == []
    assert result["current_conditions_available"] is False


@pytest.mark.parametrize("period", [2, 250])
async def test_rsi_minimum_and_maximum_period_warmup(tmp_path, monkeypatch, period):
    result, _ = await analyze(
        tmp_path,
        monkeypatch,
        candles(list(range(1, period + 2))),
        indicators=[{"kind": "RSI", "period": period}],
    )
    assert result["status"] == "READY"
    assert result["indicators"][0]["required_bars"] == period + 1
    assert result["indicators"][0]["points"][-1]["value"] == 100


@pytest.mark.parametrize(
    "overrides",
    [
        {"count": 1001},
        {"offset": -1},
        {"offset": 999, "count": 2},
        {"output_count": 51},
        {"period_type": 21},
        {"period_type": True},
        {"count": "10"},
        {"contract": "bad/code"},
        {"rsi_oversold": 70, "rsi_overbought": 30},
        {"rsi_overbought": float("inf")},
        {"indicators": []},
        {"indicators": [{"kind": "RSI", "period": 1}]},
        {"indicators": [{"kind": "SMA", "period": 251}]},
        {"indicators": [{"kind": "SMA", "period": True}]},
        {"indicators": [{"kind": "ATR", "period": 14}]},
        {"indicators": [{"kind": "SMA", "period": 2}] * 2},
    ],
)
def test_analysis_parameters_are_strict_and_bounded(overrides):
    with pytest.raises(ValidationError):
        AnalysisRequest.model_validate({"contract": "USDJPY", **overrides})


async def test_source_receives_validated_normalized_contract(tmp_path):
    backend = TraderBackend(settings(tmp_path))
    backend._client = SimpleNamespace(get_completed_bars=AsyncMock(return_value=[]))
    result = await backend.analyze_indicators([AnalysisRequest(contract="usdjpy")])
    assert result.results[0].status == "UNAVAILABLE"
    backend._client.get_completed_bars.assert_awaited_once_with(
        contract="USDJPY",
        period_type=1,
        count=200,
    )
