from trader_api_mcp.models import ExecutionResult, ExecutionState


def test_execution_result_has_explicit_ambiguous_state() -> None:
    result = ExecutionResult(
        intent_id="intent",
        state=ExecutionState.UNKNOWN,
        operation="market_order",
        message="Do not retry.",
    )

    assert result.state is ExecutionState.UNKNOWN
    assert result.reconciled is False


def test_order_intent_exposes_confirmation_and_execution_price_source() -> None:
    from trader_api_mcp.models import OrderIntent

    intent = OrderIntent(
        intent_id="intent",
        confirmation_token="token",
        operation="market_order",
        contract="LLG",
        amount=10,
        side="BUY",
        expires_at=1.0,
    )

    assert intent.confirmation_token == "token"
    assert intent.execution_price_source == "SERVER_LATEST_PRICE"
