import httpx

from trader_api_mcp.trader_client import TraderApiClient, _http_error_guidance


def test_order_detail_404_points_to_position_routing_without_fallback():
    category, action, tools = _http_error_guidance("/api/getOrderDetail", 404)

    assert category == "not_found"
    assert "addOrder" in action
    assert tools == ("get_position_detail", "get_open_positions")


def test_chart_open_price_404_points_to_semantically_different_reads():
    category, action, tools = _http_error_guidance(
        "/api/instrument/NZDJPY/open-price", 404,
    )

    assert category == "market_data"
    assert "chart open price" in action
    assert tools == ("get_latest_chart_bar", "get_latest_quote")


def test_cli_health_command_is_not_advertised_as_an_mcp_tool():
    for status in (401, 403, 503):
        _, action, tools = _http_error_guidance("/api/accountBalance", status)

        assert "doctor" in action or "service status" in action
        assert "trader-api-mcp-health" not in tools


def test_http_error_message_is_actionable_without_echoing_upstream_payload():
    response = httpx.Response(401, json={"message": "invalid token"})

    try:
        TraderApiClient._raise_for_status(response, "/api/accountBalance")
    except RuntimeError as error:
        message = str(error)
    else:
        raise AssertionError("expected ApiError")

    assert "category=authentication" in message
    assert "saved API key" in message
    assert "invalid token" not in message
