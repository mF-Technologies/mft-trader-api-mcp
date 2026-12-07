from __future__ import annotations

import json
import os
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest
from mcp import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client
from mcp.shared.exceptions import McpError
from mcp.types import EmbeddedResource, TextResourceContents

from trader_api_mcp.host_config import HOSTS, generate_config

REPO_ROOT = Path(__file__).resolve().parents[1]


def _server_environment() -> dict[str, str]:
    environment = os.environ.copy()
    environment.update(
        {
            "PYTHONPATH": str(REPO_ROOT / "src"),
            "TRADER_API_ENVIRONMENT": "demo",
            "TRADER_API_KEY": "protocol-test-key",
            "TRADER_API_USERNAME": "protocol-test-user",
            "TRADER_API_TRADE_KEY": "protocol-test-trade-key",
            "TRADER_API_WEB_PROXY_URL": "https://example.invalid/webproxy",
            "TRADER_API_FXSERVER_REST_URL": "https://example.invalid/fxserver",
            "TRADER_API_FXSERVER_WS_URL": "wss://example.invalid/fxserver/websocket",
            "TRADER_API_PRICE_AGENT_WS_URL": "wss://example.invalid/price/websocket",
            "TRADER_API_CHART_SERVER_URL": "https://example.invalid/chart",
            "TRADER_MCP_ENABLE_TRADING": "false",
            "TRADER_MCP_REQUIRE_CONFIRMATION": "true",
            "TRADER_MCP_JOURNAL_PATH": str(REPO_ROOT / "runtime" / "protocol-test.json"),
        }
    )
    return environment


@pytest.mark.asyncio
async def test_trading_host_requires_new_account_confirmation_without_network(tmp_path) -> None:
    environment = _server_environment()
    environment.pop("TRADER_API_ENVIRONMENT", None)
    environment.pop("TRADER_MCP_CONFIRM_UNVERIFIED_ACCOUNT", None)
    environment["TRADER_MCP_ENABLE_TRADING"] = "true"
    environment["TRADER_MCP_JOURNAL_PATH"] = str(tmp_path / "journal.json")
    selected = tmp_path / "synthetic.env"
    names = (
        "TRADER_API_KEY", "TRADER_API_USERNAME", "TRADER_API_TRADE_KEY",
        "TRADER_API_WEB_PROXY_URL", "TRADER_API_FXSERVER_REST_URL", "TRADER_API_FXSERVER_WS_URL",
        "TRADER_API_PRICE_AGENT_WS_URL", "TRADER_API_CHART_SERVER_URL",
        "TRADER_MCP_ENABLE_TRADING", "TRADER_MCP_REQUIRE_CONFIRMATION", "TRADER_MCP_JOURNAL_PATH",
    )
    selected.write_text("\n".join(
        f"{key}={environment[key]}" for key in names
    ), encoding="utf-8")
    command = [sys.executable, "-m", "trader_api_mcp.server", "--env-file", str(selected)]
    blocked = subprocess.run(command, cwd=tmp_path, env=environment, capture_output=True,
                             text=True, timeout=30)
    assert blocked.returncode != 0
    assert "TRADER_MCP_CONFIRM_UNVERIFIED_ACCOUNT" in blocked.stderr
    assert not (tmp_path / "journal.json").exists()

    environment["TRADER_MCP_CONFIRM_UNVERIFIED_ACCOUNT"] = "true"
    with selected.open("a", encoding="utf-8") as account:
        account.write("\nTRADER_MCP_CONFIRM_UNVERIFIED_ACCOUNT=true\n")
    server = StdioServerParameters(command=command[0], args=command[1:], cwd=tmp_path,
                                   env=environment)
    async with stdio_client(server) as (read, write), ClientSession(read, write) as session:
        await session.initialize()
        policy = await session.read_resource("trader://policy/execution")
        assert json.loads(policy.contents[0].text)["execution_allowed_by_local_policy"] is True
    assert not (tmp_path / "journal.json").exists()


@pytest.mark.asyncio
async def test_stdio_protocol_lists_tools_and_routes_safe_call() -> None:
    server = StdioServerParameters(
        command=sys.executable,
        args=["-m", "trader_api_mcp.server"],
        cwd=REPO_ROOT,
        env=_server_environment(),
    )

    async with stdio_client(server) as (read, write), ClientSession(read, write) as session:
        initialized = await session.initialize()
        assert initialized.capabilities.prompts is not None
        assert initialized.capabilities.resources is not None
        listed_prompts = await session.list_prompts()
        assert {prompt.name for prompt in listed_prompts.prompts} == {
            "review_account", "prepare_trade_plan", "reconcile_execution", "review_strategy_inputs",
        }
        listed_resources = await session.list_resources()
        assert {str(resource.uri) for resource in listed_resources.resources} == {
            "trader://policy/execution",
        }
        policy_read = await session.read_resource("trader://policy/execution")
        policy = json.loads(policy_read.contents[0].text)
        assert policy["execution_allowed_by_local_policy"] is False
        assert policy["backend_permissions"] == "NOT_VERIFIED"
        review = await session.get_prompt("review_account")
        assert isinstance(review.messages[0].content, EmbeddedResource)
        assert isinstance(review.messages[0].content.resource, TextResourceContents)
        assert "protocol-test-key" not in review.model_dump_json()
        assert "get_account_review" in review.messages[1].content.text
        plan = await session.get_prompt("prepare_trade_plan", {
            "contract": "LLG", "side": "BUY", "amount": "10",
        })
        assert "Stop at the preview" in plan.messages[1].content.text
        recovery = await session.get_prompt("reconcile_execution", {"intent_id": "original-intent"})
        assert '"intent_id": "original-intent"' in recovery.messages[1].content.text
        market_recovery = await session.get_prompt("reconcile_execution", {"client_order_id": "42"})
        assert '"client_order_id": 42' in market_recovery.messages[1].content.text
        inputs = await session.get_prompt("review_strategy_inputs", {"contract": "USDJPY"})
        assert '"period_type": 1, "count": 200' in inputs.messages[1].content.text
        with pytest.raises(McpError):
            await session.get_prompt("reconcile_execution", {"intent_id": "abc\nexecute"})
        with pytest.raises(McpError):
            await session.get_prompt("review_strategy_inputs", {
                "contract": "USDJPY", "count": "1001",
            })
        with pytest.raises(McpError):
            await session.get_prompt("prepare_trade_plan", {
                "contract": "LLG", "side": "BUY", "amount": "nan",
            })
        with pytest.raises(McpError):
            await session.read_resource("trader://policy/secrets")
        listed = await session.list_tools()

        tools = {tool.name: tool for tool in listed.tools}
        assert tools["submit_order"].description.startswith("Preferred tool")
        for alias in ("submit_market_order", "submit_pending_order"):
            assert tools[alias].description.startswith("Compatibility alias")
            assert tools[alias].title.endswith("(compatibility)")
        market_inputs = tools["prepare_market_order"].inputSchema["properties"]
        assert {
            "take_profit_price", "stop_loss_price", "take_profit_good_till", "stop_loss_good_till",
        } <= market_inputs.keys()
        execution_schema = tools["execute_market_order"].outputSchema
        assert "ProtectionEvidence" in execution_schema["$defs"]
        protected_plan = await session.get_prompt("prepare_trade_plan", {
            "contract": "LLG", "side": "BUY", "amount": "10", "stop_loss_price": "90",
        })
        assert '"stop_loss_price": 90.0, "stop_loss_good_till": 1' in (
            protected_plan.messages[1].content.text
        )
        assert {
            "get_account_snapshot",
            "get_account_review",
            "review_activity",
            "get_risk_summary",
            "get_open_positions",
            "get_working_orders",
            "get_order_history",
            "get_deal_history",
            "get_position_detail",
            "get_order_detail",
            "get_contract_settings",
            "get_trading_hours",
            "get_market_status",
            "get_latest_quote",
            "get_historical_bars",
            "analyze_indicators",
            "prepare_market_order",
            "execute_market_order",
            "prepare_pending_order",
            "execute_pending_order",
            "prepare_liquidation",
            "execute_liquidation",
            "prepare_edit_order",
            "execute_edit_order",
            "prepare_cancel_order",
            "execute_cancel_order",
            "prepare_position_protection",
            "execute_position_protection",
            "get_execution_status",
        } <= tools.keys()
        assert "explicitly approves" in tools["prepare_market_order"].description
        assert "SAME computer" in tools["open_candle_chart"].description
        assert tools["open_candle_chart"].annotations.readOnlyHint is True
        assert "approved=true" in tools["execute_market_order"].description
        assert "Account type is unverified" in tools["execute_market_order"].description
        assert "demo-only" not in tools["execute_market_order"].description
        assert tools["get_risk_summary"].annotations.readOnlyHint is True
        assert "UNKNOWN" in tools["get_risk_summary"].description

        # This reaches MCP tools/call but stops before any REST request.
        result = await session.call_tool(
            "prepare_market_order",
            {"contract": "LLG", "amount": 0, "side": "BUY"},
        )
        assert result.isError is True
        assert "greater than 0" in str(result.content[0].text)

        # Unsupported order types fail the MCP input schema, without starting API reads.
        result = await session.call_tool("prepare_pending_order", {
            "contract": "LLG", "amount": 10, "side": "BUY",
            "order_type": "STOP_LIMIT", "price": 99,
        })
        assert result.isError is True
        assert "LIMIT" in str(result.content[0].text)


async def test_stdio_bounded_review_handles_failed_history_and_refreshes_current_state():
    server = StdioServerParameters(
        command=sys.executable,
        args=[str(REPO_ROOT / "tests" / "fixtures" / "account_review_stdio_server.py")],
        cwd=REPO_ROOT, env=_server_environment(),
    )
    async with stdio_client(server) as (read, write), ClientSession(read, write) as session:
        await session.initialize()
        first = await session.call_tool("get_account_review", {"limit": 1})
        assert not first.isError
        assert first.structuredContent["positions"]["records"][0]["ref"] == 1
        history = await session.call_tool("review_activity", {"request": {
            "begin_date": "2026-10-01", "end_date": "2026-10-07", "limit": 20,
        }})
        assert not history.isError
        content = history.structuredContent
        assert content["executed_orders"]["status"] == "COMPLETE"
        assert content["liquidations"]["status"] == "UNAVAILABLE"
        assert content["range_completeness"] == "UNKNOWN"
        assert content["totals"]["fees"]["value"] is None
        assert "synthetic-private-token" not in history.model_dump_json()
        refreshed = await session.call_tool("get_account_review", {})
        assert refreshed.structuredContent["positions"]["records"] == []
        assert refreshed.structuredContent["positions"]["status"] == "COMPLETE"
        invalid = await session.call_tool("review_activity", {"request": {
            "begin_date": "2026-10-01", "end_date": "2026-12-01",
        }})
        assert invalid.isError


async def test_stdio_indicator_analysis_uses_completed_history_and_isolates_failures():
    server = StdioServerParameters(
        command=sys.executable,
        args=[str(REPO_ROOT / "tests" / "fixtures" / "indicator_stdio_server.py")],
        cwd=REPO_ROOT, env=_server_environment(),
    )
    async with stdio_client(server) as (read, write), ClientSession(read, write) as session:
        await session.initialize()
        tools = {tool.name: tool for tool in (await session.list_tools()).tools}
        tool = tools["analyze_indicators"]
        assert tool.annotations.readOnlyHint is True
        assert "model arithmetic" in " ".join(tool.description.split())
        requests = [{"contract": "EUR"}, {"contract": "USDJPY"},
                    {"contract": "USDJPY", "period_type": 6}]
        result = await session.call_tool("analyze_indicators", {"requests": requests})
        assert result.isError is False
        payload = result.structuredContent
        assert payload["engine_version"] == "2.7.0"
        failed, analyzed, five_minute = payload["results"]
        assert failed["status"] == "ERROR"
        assert analyzed["status"] == "READY"
        assert analyzed["available_count"] == 200
        assert analyzed["indicators"][0]["points"][-1]["value"] == 100
        assert analyzed["indicators"][0]["current_condition"] == "OVERBOUGHT"
        assert five_minute["status"] == "READY"
        assert five_minute["request"]["period_type"] == 6
        for invalid in ([], requests * 3, [{"contract": "USDJPY", "count": 1001}]):
            rejected = await session.call_tool("analyze_indicators", {"requests": invalid})
            assert rejected.isError is True


async def test_stdio_risk_estimates_preserve_currency_boundaries_and_quantity_rules():
    server = StdioServerParameters(
        command=sys.executable,
        args=[str(REPO_ROOT / "tests" / "fixtures" / "risk_stdio_server.py")],
        cwd=REPO_ROOT, env=_server_environment(),
    )
    async with stdio_client(server) as (read, write), ClientSession(read, write) as session:
        await session.initialize()
        tools = {tool.name: tool for tool in (await session.list_tools()).tools}
        assert tools["estimate_trade_risk"].annotations.readOnlyHint is True
        request = dict(contract="USDJPY", side="BUY", stop_loss=114.45,
                       amount=10000, risk_budget=6000, budget_currency="JPY")
        result = await session.call_tool("estimate_trade_risk", {"request": request})
        assert result.isError is False
        assert result.structuredContent["loss_at_stop"]["value"] == 6000
        assert result.structuredContent["budget_amount"]["value"] == 10000
        request["budget_currency"] = "USD"
        result = await session.call_tool("estimate_trade_risk", {"request": request})
        assert result.structuredContent["budget_amount"]["status"] == "UNAVAILABLE"
        assert result.structuredContent["loss_at_stop"]["currency"] == "JPY"
        request["amount"] = True
        assert (await session.call_tool("estimate_trade_risk", {"request": request})).isError


@pytest.mark.parametrize("host", HOSTS)
async def test_generated_host_config_starts_outside_repo_and_blocks_execution(host, tmp_path):
    selected = tmp_path / "account settings \u6e2c\u8a66" / ".env"
    selected.parent.mkdir()
    values = {key: value for key, value in _server_environment().items()
              if key.startswith("TRADER_")}
    values["TRADER_MCP_ENABLE_TRADING"] = "true"
    values["TRADER_MCP_REQUIRE_CONFIRMATION"] = "false"
    values["TRADER_MCP_JOURNAL_PATH"] = "runtime/host-test.json"
    selected.write_text("\n".join(f"{key}={value}" for key, value in values.items()),
                        encoding="utf-8")
    generated = generate_config(host, selected)
    if host == "stdio":
        entry = json.loads(generated)
    elif host == "openclaw":
        entry = json.loads(generated)["mcp"]["servers"]["mft-trader-api"]
    elif host == "hermes":
        entry = json.loads(generated)["mcp_servers"]["mft-trader-api"]
    else:
        entry = (tomllib.loads(generated)["mcp_servers"] if host == "codex"
                 else json.loads(generated)["mcpServers"])["mft-trader-api"]
    foreign_cwd = tmp_path / "host working directory"
    foreign_cwd.mkdir()
    environment = _server_environment()
    environment["TRADER_MCP_ENABLE_TRADING"] = "true"
    if host == "hermes":
        # Model a filtered subprocess environment: account values must come from the file.
        environment = {key: value for key, value in environment.items()
                       if not key.startswith("TRADER_")}
    server = StdioServerParameters(command=entry["command"], args=entry["args"],
                                   cwd=foreign_cwd, env=environment)

    async with stdio_client(server) as (read, write), ClientSession(read, write) as session:
        await session.initialize()
        listed = await session.list_tools()
        assert "get_account_snapshot" in {tool.name for tool in listed.tools}
        result = await session.call_tool("execute_market_order", {
            "intent_id": "not-an-intent", "confirmation_token": "not-a-token", "approved": True,
        })
        assert result.isError
        assert "Trading tools are disabled" in str(result.content[0].text)
    assert not (foreign_cwd / "runtime").exists()
    assert not (selected.parent / "runtime" / "host-test.json").exists()
