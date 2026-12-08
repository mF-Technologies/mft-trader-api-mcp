import runpy
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest

from trader_api_mcp import health_check
from trader_api_mcp.health_check import _is_expected_quote_warning, _payload, _records
from trader_api_mcp.onboarding import ACCOUNT_TEMPLATE


@pytest.mark.parametrize("explicit", [
    ["--contract=USDJPY", "--bar-count=25"],
    ["--contract", "USDJPY", "--bar-count", "25"],
])
def test_manual_wrapper_preserves_explicit_options(monkeypatch, explicit):
    calls = []
    monkeypatch.setenv("MCP_HEALTH_CONTRACT", "OTHER")
    monkeypatch.setenv("MCP_HEALTH_BAR_COUNT", "100")
    monkeypatch.setattr("sys.argv", ["manual_mcp_health_check.py", *explicit])
    monkeypatch.setattr(health_check, "main", lambda arguments: calls.append(arguments))
    runpy.run_path(
        str(Path(__file__).resolve().parents[1] / "scripts/manual_mcp_health_check.py"),
        run_name="__main__",
    )
    assert calls == [explicit]


def test_payload_rejects_missing_structured_content() -> None:
    result = SimpleNamespace(isError=False, structuredContent=None, content=[])

    with pytest.raises(RuntimeError, match="no structured content"):
        _payload(result)


def test_payload_rejects_mcp_error() -> None:
    result = SimpleNamespace(
        isError=True,
        structuredContent=None,
        content=[SimpleNamespace(text="market closed")],
    )

    with pytest.raises(RuntimeError, match="market closed"):
        _payload(result)


@pytest.mark.parametrize(
    "message",
    ["No fresh quote received for TESTFX", "Market is closed", "quote is stale"],
)
def test_expected_quote_unavailability_is_warning(message: str) -> None:
    assert _is_expected_quote_warning(message) is True


def test_transport_failure_is_not_expected_quote_warning() -> None:
    assert _is_expected_quote_warning("Client is not connected") is False


def test_records_rejects_non_list_payload() -> None:
    with pytest.raises(RuntimeError, match="unexpected response shape"):
        _records({"items": []}, "Historical bars")


def test_records_unwraps_mcp_result_payload() -> None:
    assert _records({"result": [{"time": 1}]}, "Historical bars") == [{"time": 1}]


@pytest.mark.parametrize("authenticated", [False, True])
async def test_account_only_health_checks_snapshot_and_sanitizes_errors(
    monkeypatch, capsys, tmp_path, authenticated,
) -> None:
    calls = []
    monkeypatch.setattr(health_check, "load_account_settings", lambda path: None)

    class FakeSession:
        async def initialize(self):
            pass

        async def list_tools(self):
            return SimpleNamespace(tools=[SimpleNamespace(name="get_account_snapshot")])

        async def call_tool(self, name, arguments):
            calls.append(name)
            if authenticated:
                return SimpleNamespace(
                    isError=False, structuredContent={"positions": [], "orders": {}},
                )
            return SimpleNamespace(
                isError=True, content=[SimpleNamespace(text="HTTP 401 rejected synthetic-secret")],
            )

    @asynccontextmanager
    async def session_factory(*streams):
        yield FakeSession()

    @asynccontextmanager
    async def fake_stdio(parameters):
        yield (None, None)

    monkeypatch.setattr(health_check, "ClientSession", session_factory)
    monkeypatch.setattr(health_check, "stdio_client", fake_stdio)
    code = await health_check.run(tmp_path / ".env", account_only=True)
    out = capsys.readouterr().out
    assert code == int(not authenticated)
    assert calls == ["get_account_snapshot"]
    assert ("name=account status=ok" if authenticated else "category=authentication") in out
    assert "synthetic-secret" not in out


@pytest.mark.parametrize(
    ("contract_payload", "bar_payload", "expected_exit", "expected_error"),
    [
        ({"market": "TESTFX"}, [{"time": 1}], 1, "Contract settings"),
        ({"result": {"market": "TESTFX"}}, [{"time": 1}], 1, "Contract settings"),
        (
            {"result": [{"market": "TESTFX"}, "invalid-record"]},
            [{"time": 1}], 1, "Contract settings",
        ),
        ({"result": [{"market": "TESTFX"}]}, {"result": [{"time": 1}]}, 0, None),
        ({"result": [{"market": "TESTFX"}]}, [], 1, "No completed historical bars"),
        ({"result": [{"market": "TESTFX"}]}, {"result": []}, 1, "No completed historical bars"),
        ({"result": [{"market": "TESTFX"}]}, {"data": []}, 1, "No completed historical bars"),
    ],
)
@pytest.mark.parametrize("explicit_env", [False, True])
@pytest.mark.parametrize("freshness_state", ["FRESH", "STALE", "UNKNOWN", "UNAVAILABLE"])
async def test_health_check_validates_contracts_and_completed_bars(
    monkeypatch, capsys, tmp_path, contract_payload, bar_payload, expected_exit, expected_error,
    explicit_env, freshness_state,
) -> None:
    monkeypatch.chdir(tmp_path)
    selected_file = tmp_path / ".env"
    text = ACCOUNT_TEMPLATE
    for field in (
        "KEY", "USERNAME", "TRADE_KEY", "WEB_PROXY_URL", "FXSERVER_REST_URL",
        "FXSERVER_WS_URL", "PRICE_AGENT_WS_URL", "CHART_SERVER_URL",
    ):
        value = "synthetic"
        if field.endswith("URL"):
            value = "wss://example.invalid" if "WS_" in field else "https://example.invalid"
        text = text.replace(f"TRADER_API_{field}=\n", f"TRADER_API_{field}={value}\n")
    selected_file.write_text(text, encoding="utf-8")
    calls = []
    bar_records = (
        bar_payload.get("result", bar_payload.get("data"))
        if isinstance(bar_payload, dict) else bar_payload
    )
    payloads = {
        "get_account_snapshot": {"positions": [], "orders": {}},
        "get_contract_settings": contract_payload,
        "get_latest_quote": {
            "contract": "TESTFX", "bid": 1.0, "ask": 1.1, "price_tag_present": True,
            "freshness": {"status": freshness_state},
        },
        "get_historical_bars": {
            "bars": bar_records, "freshness": {"status": freshness_state},
        },
        "get_market_status": {"market_state": "UNKNOWN"},
        "get_trading_hours": {"result": []},
        "get_open_positions": {"result": []},
        "get_working_orders": {},
    }

    class FakeSession:
        async def initialize(self):
            return None

        async def list_tools(self):
            return SimpleNamespace(tools=[SimpleNamespace(name=name) for name in payloads])

        async def call_tool(self, name, arguments):
            calls.append(name)
            return SimpleNamespace(isError=False, structuredContent=payloads[name], content=[])

    @asynccontextmanager
    async def fake_stdio(server):
        assert server.env["TRADER_MCP_ENABLE_TRADING"] == "false"
        assert "--read-only" in server.args
        journal_index = server.args.index("--journal-path") + 1
        assert server.args[journal_index] == server.env["TRADER_MCP_JOURNAL_PATH"]
        assert server.args[journal_index] != str(tmp_path / "runtime" / "mcp-executions.json")
        env_index = server.args.index("--env-file") + 1
        assert server.args[env_index] == str(selected_file.resolve())
        assert server.cwd == selected_file.parent
        assert "PYTHONPATH" not in server.env
        yield None, None

    @asynccontextmanager
    async def fake_session(read, write):
        yield FakeSession()

    monkeypatch.setattr(health_check, "stdio_client", fake_stdio)
    monkeypatch.setattr(health_check, "ClientSession", fake_session)

    assert await health_check.run(
        selected_file if explicit_env else selected_file.relative_to(tmp_path),
        contract="TESTFX",
    ) == expected_exit
    output = capsys.readouterr().out
    expected_summary = "error" if expected_exit else (
        "ok" if freshness_state == "FRESH" else "warning"
    )
    assert f"SUMMARY status={expected_summary}" in output
    if freshness_state != "FRESH" and expected_error != "Contract settings":
        assert "CHECK name=quote status=warning" in output
        assert "CHECK name=quote status=ok" not in output
        if not expected_exit:
            assert "CHECK name=historical_bars status=warning" in output
    assert "get_open_positions" in calls
    assert "get_working_orders" in calls
    assert not any(name.startswith(("prepare_", "execute_")) for name in calls)
    if expected_error:
        assert expected_error in output
    if expected_error == "Contract settings":
        assert "Contract settings returned an unexpected response shape" in output
        assert "get_latest_quote" not in calls
        assert "get_historical_bars" not in calls
        assert "get_trading_hours" not in calls
    else:
        assert "get_latest_quote" in calls
        assert "get_historical_bars" in calls
        assert "get_trading_hours" in calls
        if expected_exit:
            assert "CHECK name=historical_bars status=error" in output
            assert "CHECK name=historical_bars status=ok" not in output
