from __future__ import annotations

from unittest.mock import AsyncMock

import httpx
import pytest
from pydantic import ValidationError

from trader_api_mcp.chart_viewer import ASSETS, ChartViewer
from trader_api_mcp.charts import PERIOD_LABELS, ChartRequest, chart_data
from trader_api_mcp.market_data import assess_bars
from trader_api_mcp.models import HistoricalBars
from trader_api_mcp.trader_client import ApiError


def history(**overrides) -> HistoricalBars:
    bars = [
        {"time_ms": 60_000, "open": 150.0, "high": 151.0, "low": 149.0, "close": 150.5},
        {"time_ms": 120_000, "open": 150.5, "high": 152.0, "low": 150.0, "close": 151.0},
    ]
    result = assess_bars("USDJPY", 1, 2, bars, now=181, grace_seconds=30)
    return result.model_copy(update=overrides)


def test_chart_normalizes_only_validated_completed_candles() -> None:
    data = chart_data(ChartRequest(contract="usdjpy", count=2), history())
    assert data.status == "AVAILABLE"
    assert [c.time for c in data.candles] == [60, 120]
    assert data.candles[-1].close == 151.0
    assert not data.warnings


@pytest.mark.parametrize("update", [
    {"contract": "EUR"}, {"period_type": 2}, {"bars": []},
    {"bars": history().bars + history().bars},
])
def test_mismatched_or_empty_history_is_not_plotted(update) -> None:
    data = chart_data(ChartRequest(contract="USDJPY", count=2), history(**update))
    assert data.status == "UNAVAILABLE"
    assert not data.candles


@pytest.mark.parametrize("field,value", [
    ("close", float("nan")), ("high", float("inf")), ("open", True), ("close", "151"),
    ("low", -1), ("high", 100), ("time_ms", True), ("time_ms", 60_000),
    ("time_ms", 120_001),
])
def test_even_late_invalid_bar_discards_entire_plot(field, value) -> None:
    source = history()
    source.bars[-1][field] = value
    data = chart_data(ChartRequest(contract="USDJPY", count=2), source)
    assert data.status == "UNAVAILABLE"
    assert not data.candles


def test_stale_short_history_and_breaks_remain_explicit() -> None:
    source = history(irregular_intervals=1)
    source.freshness.status = "STALE"
    data = chart_data(ChartRequest(contract="USDJPY", count=200), source)
    assert data.status == "AVAILABLE"
    assert len(data.candles) == 2
    assert data.irregular_intervals == 1
    assert len(data.warnings) == 3


def test_unknown_completion_is_not_plotted() -> None:
    source = history()
    source.freshness.status = "UNKNOWN"
    assert not chart_data(ChartRequest(contract="USDJPY"), source).candles


@pytest.mark.parametrize("update", [
    {"contract": "<script>"}, {"contract": "A" * 65}, {"count": True}, {"count": 1001},
    {"count": 1}, {"period_type": 5}, {"period_type": True}, {"period_type": 99},
    {"extra": "no"},
])
def test_selection_is_bounded_and_rejects_unverified_monthly(update) -> None:
    with pytest.raises(ValidationError):
        ChartRequest.model_validate({"contract": "USDJPY", **update})


async def test_loopback_assets_switching_and_owned_shutdown() -> None:
    read = AsyncMock(return_value=history())
    viewer = ChartViewer(read)
    try:
        opened = await viewer.open(ChartRequest(contract="USDJPY", count=2))
        assert opened.url.startswith("http://127.0.0.1:")
        assert opened.status == "AVAILABLE"
        assert opened.native_host_display == "NOT_VERIFIED"
        async with httpx.AsyncClient(base_url=viewer.base_url, trust_env=False) as client:
            page = await client.get("/")
            assert page.status_code == 200
            assert "Candlestick chart" in page.text
            assert "default-src 'none'" in page.headers["content-security-policy"]
            assert page.headers["cache-control"] == "no-store"
            for asset in ASSETS.keys() - {"index.html"}:
                response = await client.get(f"/assets/{asset}")
                assert response.status_code == 200, asset
                assert response.content
            headers = {"X-Chart-Viewer": "1"}
            periods = await client.get("/api/periods", headers=headers)
            assert [p["value"] for p in periods.json()] == list(PERIOD_LABELS)
            params = {"contract": "USDJPY", "period_type": 1, "count": 2}
            first = await client.get("/api/chart", params=params, headers=headers)
            assert first.json()["candles"][1]["time"] == 120
            read.assert_awaited_once_with("USDJPY", 1, 2)
            await client.get("/api/chart", params=params, headers=headers)
            assert read.await_count == 2
            read.return_value = history(contract="EUR", period_type=6)
            switched = await client.get("/api/chart", headers=headers, params={
                "contract": "EUR", "period_type": 6, "count": 100,
            })
            assert switched.json()["request"] == {
                "contract": "EUR", "period_type": 6, "count": 100,
            }
            read.assert_awaited_with("EUR", 6, 100)
    finally:
        await viewer.close()
    assert viewer._task is None
    async with httpx.AsyncClient(trust_env=False) as client:
        with pytest.raises((httpx.ConnectError, httpx.ConnectTimeout)):
            await client.get(viewer.base_url, timeout=1)


@pytest.mark.parametrize("headers", [
    {}, {"X-Chart-Viewer": "wrong"},
    {"X-Chart-Viewer": "1", "Origin": "https://attacker.invalid"},
    {"X-Chart-Viewer": "1", "Host": "attacker.invalid"},
    {"X-Chart-Viewer": "1", "Host": "127.0.0.1:1"},
    {"X-Chart-Viewer": "1", "Sec-Fetch-Site": "cross-site"},
    {"X-Chart-Viewer": "1", "Sec-Fetch-Site": "same-site"},
])
async def test_api_denies_cross_origin_rebinding_and_simple_requests(headers) -> None:
    read = AsyncMock(return_value=history())
    viewer = ChartViewer(read)
    viewer.base_url = "http://127.0.0.1:12345"
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=viewer.app()), base_url=viewer.base_url,
    ) as client:
        response = await client.get(
            "/api/chart?contract=USDJPY&period_type=1&count=2", headers=headers,
        )
        assert response.status_code == 403
    read.assert_not_awaited()


async def test_external_host_link_can_open_page_but_not_read_api_or_embed() -> None:
    read = AsyncMock(return_value=history())
    viewer = ChartViewer(read)
    viewer.base_url = "http://127.0.0.1:12345"
    headers = {
        "Sec-Fetch-Site": "cross-site", "Sec-Fetch-Mode": "navigate",
        "Sec-Fetch-Dest": "document",
    }
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=viewer.app()), base_url=viewer.base_url,
    ) as client:
        page = await client.get("/", headers=headers)
        assert page.status_code == 200
        assert page.headers["x-frame-options"] == "DENY"
        assert (await client.get("/api/periods", headers=headers)).status_code == 403
        assert (await client.get("/", headers={
            **headers, "Sec-Fetch-Dest": "iframe",
        })).status_code == 403
        assert (await client.get("/", headers={
            **headers, "Host": "attacker.invalid",
        })).status_code == 403
    read.assert_not_awaited()


@pytest.mark.parametrize("query", [
    "contract=USDJPY&period_type=1&count=1001", "contract=USDJPY&period_type=5&count=2",
    "contract=USDJPY&period_type=1&count=2&count=3", "contract=USDJPY&period_type=x&count=2",
    "contract=USDJPY&period_type=1&count=2&path=.env",
    "contract=%3Cscript%3E&period_type=1&count=2",
])
async def test_invalid_browser_selections_do_not_reach_backend(query) -> None:
    read = AsyncMock(return_value=history())
    viewer = ChartViewer(read)
    viewer.base_url = "http://127.0.0.1:12345"
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=viewer.app()), base_url=viewer.base_url,
    ) as client:
        response = await client.get(f"/api/chart?{query}", headers={"X-Chart-Viewer": "1"})
        assert response.status_code == 400
        assert (await client.get("/assets/.env")).status_code == 404
        assert (await client.post("/api/chart")).status_code == 405
    read.assert_not_awaited()


@pytest.mark.parametrize("error", [ApiError("SECRET upstream detail"), TimeoutError(),
                                        ValueError("SECRET JSON"), OSError("SECRET path")])
async def test_unavailable_mapping_or_transport_is_sanitized(error) -> None:
    viewer = ChartViewer(AsyncMock(side_effect=error))
    data = await viewer.load(ChartRequest(contract="USDJPY"))
    assert data.status == "UNAVAILABLE"
    assert "SECRET" not in data.model_dump_json()
    assert not data.candles


async def test_concurrent_open_reuses_one_listener_and_retains_no_more_than_16_selections() -> None:
    import asyncio

    read = AsyncMock(return_value=history())
    viewer = ChartViewer(read)
    try:
        views = await asyncio.gather(*[
            viewer.open(ChartRequest(contract="USDJPY", count=n)) for n in range(2, 21)
        ])
        assert len({view.url.split("?")[0] for view in views}) == 1
        assert len(viewer._initial) == 16
    finally:
        await viewer.close()
