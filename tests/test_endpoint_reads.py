import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from mcp.shared.memory import create_connected_server_and_client_session

from trader_api_mcp.backend import TraderBackend
from trader_api_mcp.config import Settings
from trader_api_mcp.endpoint_reads import EndpointReads
from trader_api_mcp.server import create_server
from trader_api_mcp.trader_client import TraderApiClient


@pytest.fixture
async def sandbox(tmp_path, monkeypatch):
    settings = Settings(
        environment="demo", api_key="synthetic-key", username="synthetic-user",
        trade_key="synthetic-trade-key", web_proxy_url="https://wp.invalid",
        fxserver_rest_url="https://fx.invalid", fxserver_ws_url="wss://fx.invalid",
        price_agent_ws_url="wss://price.invalid", chart_server_url="https://chart.invalid",
        enable_trading=False, require_confirmation=True,
        journal_path=str(tmp_path / "journal.json"),
    )
    backend = TraderBackend(settings)
    client = TraderApiClient(
        web_proxy_url=settings.web_proxy_url, fxserver_url=settings.fxserver_rest_url,
        chart_server_url=settings.chart_server_url, api_key=settings.api_key,
    )
    client._auth_headers = AsyncMock(return_value={"Authorization": "Bearer fixture"})
    backend._client = client
    backend.start, backend.close = AsyncMock(), AsyncMock()
    monkeypatch.setattr("trader_api_mcp.server.TraderBackend", lambda _: backend)
    async with client:
        yield SimpleNamespace(backend=backend, client=client, server=create_server(settings))


DATES = {"begin_date": "2026-06-01", "end_date": "2026-06-30", "currency": "display"}
DATE_PARAMS = {"beginDate": "2026-06-01", "endDate": "2026-06-30", "currency": "display"}


@pytest.mark.parametrize(("tool", "args", "route", "params", "payload", "result"), [
    ("get_account_balance", {}, "accountBalance", None, {"equity": 10}, {"equity": 10}),
    ("get_account_currencies", {}, "accountInformation", {},
     {"displayCurr": "USD", "address": "fixture address", "tradeKey": "fixture-key"},
     {"displayCurr": "USD"}),
    ("get_contract_setting", {"contract": " usdJpy "}, "getContractSetting",
     {"contract": "USDJPY"}, {"market": "USDJPY"}, {"market": "USDJPY"}),
    ("get_cash_movements", DATES, "cashMovement", DATE_PARAMS, [{"amount": 2}], [{"amount": 2}]),
    ("get_statement_summary", DATES, "statementSummary", DATE_PARAMS,
     {"balance": 10}, {"balance": 10}),
    ("get_report_open_positions", {"end_date": "2026-06-30"}, "openPosition",
     {"endDate": "2026-06-30", "currency": "settle"}, [{"ref": 2}], [{"ref": 2}]),
    ("get_last_trade_streak", {}, "lastConsecutiveTrade", {},
     {"exist": True, "account": "fixture-owner", "pnl": 3}, {"exist": True, "pnl": 3}),
    ("get_today_liquidations", {}, "getLiquidationToday", {},
     {"liquidations": [{"liqRef": 2}]}, [{"liqRef": 2}]),
    ("get_liquidation_detail", {"liquidation_ref": " 42 "}, "getLiquidationDetail",
     {"ref": "42"}, {"pnl": 2}, {"pnl": 2}),
])
async def test_account_endpoint_tools(sandbox, tool, args, route, params, payload, result):
    sandbox.client._request = AsyncMock(return_value=httpx.Response(200, json=payload))
    async with create_connected_server_and_client_session(sandbox.server) as session:
        tools = {item.name: item for item in (await session.list_tools()).tools}
        assert tools[tool].annotations.readOnlyHint is True
        response = await session.call_tool(tool, args)
        assert not response.isError
        content = response.structuredContent
        assert content == ({"result": result} if isinstance(result, list) else result)
    base = "https://fx.invalid" if tool == "get_account_balance" else "https://wp.invalid/api"
    call = {"headers": {"Authorization": "Bearer fixture"}}
    if params is not None:
        call["params"] = params
    sandbox.client._request.assert_awaited_once_with("GET", f"{base}/{route}", **call)


@pytest.mark.parametrize(("tool", "route", "payload"), [
    ("get_chart_open_price", "open-price", {"open": 149.6}),
    ("get_chart_live_statistics", "live-statistics", {"5min": {"high": 150.1}}),
    ("get_latest_chart_bar", "getLastBar/6", {"time": 1790000000000}),
])
async def test_chart_tools_request_mapped_instrument_without_auth(sandbox, tool, route, payload):
    sandbox.client._request = AsyncMock(side_effect=[
        httpx.Response(200, json={"USDJPY": "USDJPY-CHART"}),
        httpx.Response(200, json=payload),
    ])
    async with create_connected_server_and_client_session(sandbox.server) as session:
        args = {"contract": "USDJPY"}
        if tool == "get_latest_chart_bar":
            args["period_type"] = 6
        response = await session.call_tool(tool, args)
        assert not response.isError and response.structuredContent == payload
    assert [call.args for call in sandbox.client._request.await_args_list] == [
        ("GET", "https://fx.invalid/chartCode"),
        ("GET", f"https://chart.invalid/api/instrument/USDJPY-CHART/{route}"),
    ]
    assert all(not call.kwargs for call in sandbox.client._request.await_args_list)
    sandbox.client._auth_headers.assert_not_awaited()


@pytest.mark.parametrize(("tool", "url"), [
    ("get_chart_codes", "https://fx.invalid/chartCode"),
    ("get_chart_instruments", "https://chart.invalid/api/instrumentnames"),
])
async def test_chart_mapping_operations(sandbox, tool, url):
    payload = {"USDJPY": "USDJPY-CHART"}
    sandbox.client._request = AsyncMock(return_value=httpx.Response(200, json=payload))
    async with create_connected_server_and_client_session(sandbox.server) as session:
        response = await session.call_tool(tool, {})
        assert not response.isError and response.structuredContent == payload
    sandbox.client._request.assert_awaited_once_with("GET", url)


async def test_rejects_invalid_and_unmapped_inputs_and_malformed_response(sandbox):
    sandbox.client._request = AsyncMock(return_value=httpx.Response(200, json={}))
    async with create_connected_server_and_client_session(sandbox.server) as session:
        assert (await session.call_tool("get_cash_movements", {
            **DATES, "end_date": "2026-07-31",
        })).isError
        assert (await session.call_tool("get_report_open_positions", {
            "end_date": "2026-02-30",
        })).isError
        assert (await session.call_tool(
            "get_liquidation_detail", {"liquidation_ref": "n/a"},
        )).isError
        sandbox.client._request.assert_not_awaited()
        assert (await session.call_tool("get_chart_open_price", {"contract": "USDJPY"})).isError
        sandbox.client._request.assert_awaited_once_with("GET", "https://fx.invalid/chartCode")
        assert (await session.call_tool("get_today_liquidations", {})).isError


@pytest.mark.parametrize("outcome", ["event", "timeout", "upstream_error", "refresh", "empty"])
async def test_position_notification_is_bounded_and_closes_stream(sandbox, outcome):
    closed = asyncio.Event()

    class Stream(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield b'event: WorkingOrderUpdate\ndata: {"orderNos":["99"]}\n\n'
            yield b'event: ExecutedOrderUpdate\ndata: {"orderNos":["98"]}\n\n'
            yield b'event: PositionUpdate\ndata: {"added":[],"modified":[],"deleted":[]}\n\n'
            if outcome in {"event", "refresh"}:
                yield b'event: PositionUpdate\ndata: {"added":[{"ref":"42"}],"deleted":[24]}\n\n'
            if outcome == "timeout":
                await asyncio.Event().wait()

        async def aclose(self):
            closed.set()

    authorization = []

    def respond(request):
        assert str(request.url) == "https://fx.invalid/updateEventStream"
        assert request.headers["Accept"] == "text/event-stream"
        authorization.append(request.headers["Authorization"])
        if outcome == "refresh" and len(authorization) == 1:
            return httpx.Response(401)
        if outcome == "upstream_error":
            return httpx.Response(503)
        return httpx.Response(200, stream=Stream(), headers={"Content-Type": "text/event-stream"})

    sandbox.client.access_token = AsyncMock(return_value="refreshed")
    original = sandbox.client._http
    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as transport:
        sandbox.client._http = transport
        try:
            if outcome == "timeout":
                assert await EndpointReads(sandbox.backend).next_position_update(1) is None
            else:
                async with create_connected_server_and_client_session(sandbox.server) as session:
                    response = await session.call_tool(
                        "wait_for_position_update", {"wait_seconds": 1},
                    )
                    assert response.isError == (outcome in {"upstream_error", "empty"})
                    if outcome in {"event", "refresh"}:
                        assert response.structuredContent == {
                            "status": "UPDATE_OBSERVED", "affected_refs": ["24", "42"],
                        }
        finally:
            sandbox.client._http = original
    assert closed.is_set() == (outcome != "upstream_error")
    if outcome == "refresh":
        sandbox.client.access_token.assert_awaited_once_with(force=True)
        assert authorization == ["Bearer fixture", "Bearer refreshed"]
    else:
        sandbox.client.access_token.assert_not_awaited()
        assert authorization == ["Bearer fixture"]
