import subprocess
import sys
from dataclasses import replace
from unittest.mock import AsyncMock

import pytest

from trader_api_mcp.backend import TraderBackend
from trader_api_mcp.config import Settings
from trader_api_mcp.models import ExecutionState, Freshness, Quote


@pytest.fixture
def settings(tmp_path):
    return Settings(
        environment="demo",
        api_key="synthetic-key",
        username="synthetic-user",
        trade_key="synthetic-trade",
        web_proxy_url="https://wp.invalid",
        fxserver_rest_url="https://fx.invalid",
        fxserver_ws_url="wss://fx.invalid",
        price_agent_ws_url="wss://price.invalid",
        chart_server_url="https://chart.invalid",
        journal_path=str(tmp_path / "orders.json"),
        enable_trading=True,
        require_confirmation=True,
    )


def try_journal_in_child(path):
    return subprocess.run([
        sys.executable, "-B", "-c",
        "import sys; from trader_api_mcp.execution.state import ExecutionJournal; "
        "journal = ExecutionJournal(sys.argv[1]); journal.acquire(); journal.load()",
        path,
    ], text=True, capture_output=True, timeout=20)


async def test_other_process_cannot_overwrite_unknown_submission(settings):
    owner = TraderBackend(settings)
    other = TraderBackend(replace(settings, enable_trading=False))
    await owner.start()
    try:
        owner.contract_settings = AsyncMock(return_value=[{
            "market": "USDJPY", "enabled": True, "contractSize": 100_000,
            "minTradeLot": 0.01, "minLotIncrementUnit": 0.01, "maxTradeLot": 1,
        }])
        owner.latest_quote = AsyncMock(return_value=Quote(
            contract="USDJPY", bid=149.50, ask=149.51, price_tag_present=True,
            freshness=Freshness(status="FRESH"),
        ))
        intent = await owner.prepare_market_order(
            "USDJPY", 1000, "BUY", 120, key_by_client_order_id=True,
        )
        owner._record_submission(owner._intents[intent.intent_id])
        blocked = try_journal_in_child(settings.journal_path)
        assert blocked.returncode != 0
        assert "Execution journal is already in use" in blocked.stderr
        with pytest.raises(RuntimeError, match="Execution journal is already in use"):
            await other.start()
        await other.close()
    finally:
        await owner.close()

    released = try_journal_in_child(settings.journal_path)
    assert released.returncode == 0, released.stderr
    await other.start()
    try:
        result = other.execution_status(intent.intent_id)
        assert result is not None
        assert result.state == ExecutionState.UNKNOWN
        assert result.client_order_id == int(intent.intent_id)
    finally:
        await other.close()


async def test_invalid_journal_releases_lock_after_failed_start(settings, tmp_path):
    (tmp_path / "orders.json").write_text("invalid", encoding="utf-8")
    for _ in range(2):
        with pytest.raises(RuntimeError, match="Execution journal cannot be loaded safely"):
            await TraderBackend(settings).start()
