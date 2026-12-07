"""Synthetic stdio-to-browser-HTTP journey; no real account or mutation."""

import sys
from pathlib import Path

import httpx
import pytest
from mcp import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client
from test_mcp_stdio import _server_environment

ROOT = Path(__file__).resolve().parents[1]


async def test_chart_tool_returns_working_read_only_loopback_link() -> None:
    server = StdioServerParameters(
        command=sys.executable, args=[str(ROOT / "tests/fixtures/indicator_stdio_server.py")],
        cwd=ROOT, env=_server_environment(),
    )
    async with stdio_client(server) as (read, write), ClientSession(read, write) as session:
        await session.initialize()
        invalid = await session.call_tool("open_candle_chart", {"request": {
            "contract": "USDJPY", "count": 1001,
        }})
        assert invalid.isError
        opened = await session.call_tool("open_candle_chart", {"request": {
            "contract": "USDJPY", "period_type": 6, "count": 40,
        }})
        assert not opened.isError
        data = opened.structuredContent
        assert data is not None
        assert data["status"] == "AVAILABLE"
        assert data["bar_count"] == 40
        assert data["native_host_display"] == "NOT_VERIFIED"
        url = data["url"]
        assert "placeholder" not in url and "key" not in url
        async with httpx.AsyncClient(trust_env=False) as client:
            page = await client.get(url)
            assert page.status_code == 200
            assert "Candles" in page.text
            endpoint = url.replace("/?", "/api/chart?")
            history = await client.get(endpoint, headers={"X-Chart-Viewer": "1"})
            assert history.json()["request"]["period_type"] == 6
            assert len(history.json()["candles"]) == 40
    async with httpx.AsyncClient(trust_env=False) as client:
        with pytest.raises((httpx.ConnectError, httpx.ConnectTimeout)):
            await client.get(url, timeout=1)
