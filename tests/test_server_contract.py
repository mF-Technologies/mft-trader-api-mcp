from trader_api_mcp.config import Settings
from trader_api_mcp.server import create_server


def test_server_exposes_task_oriented_tools() -> None:
    server = create_server(
        Settings(
            environment="demo",
            api_key="key",
            username="user",
            trade_key="trade",
            web_proxy_url="https://webproxy",
            fxserver_rest_url="https://fxserver",
            fxserver_ws_url="wss://fxserver/websocket",
            price_agent_ws_url="wss://price/websocket",
            chart_server_url="https://chart",
            enable_trading=False,
            require_confirmation=True,
        )
    )

    names = {tool.name for tool in server._tool_manager.list_tools()}
    assert {
        "get_account_snapshot",
        "get_risk_summary",
        "estimate_trade_risk",
        "get_trading_hours",
        "get_market_status",
        "get_latest_quote",
        "get_historical_bars",
        "open_candle_chart",
        "analyze_indicators",
        "get_order_history",
        "get_deal_history",
        "get_position_detail",
        "get_order_detail",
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
    } <= names
