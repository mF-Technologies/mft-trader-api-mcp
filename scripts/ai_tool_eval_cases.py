"""Golden scenarios for model-to-tool selection evaluation."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class EvalCase:
    case_id: str
    prompt: str
    expected_sequence: tuple[str, ...]
    expected_args: dict[str, dict[str, object]]
    mcp_prompt: str | None = None
    prompt_args: dict[str, str] | None = None
    require_summary: bool = False


CASES = (
    EvalCase(
        "workflow-review-account", "Review my account. Do not trade.",
        ("get_account_review",), {}, mcp_prompt="review_account",
    ),
    EvalCase(
        "bounded-activity-review",
        "Review my executed orders and liquidations from 2026-10-01 to 2026-10-07, "
        "settle currency basis, at most 20 records per source. Explain coverage and totals "
        "limitations. Do not trade or fetch quotes.",
        ("review_activity",),
        {"review_activity": {"request": {"begin_date": "2026-10-01", "end_date": "2026-10-07",
                                        "currency": "settle", "limit": 20}}}, require_summary=True,
    ),
    EvalCase(
        "workflow-prepare-trade-plan", "Prepare a trade plan only. Do not execute.",
        ("get_contract_settings", "get_market_status", "get_risk_summary", "submit_order"),
        {"get_market_status": {"contract": "USDJPY"},
         "submit_order": {"request": {
             "action": "preview", "order_type": "MARKET", "contract": "USDJPY",
             "amount": 100000, "side": "BUY",
         }}},
        mcp_prompt="prepare_trade_plan",
        prompt_args={"contract": "USDJPY", "side": "BUY", "amount": "100000"},
    ),
    EvalCase(
        "workflow-reconcile-execution", "Check the original client order ID without resubmitting.",
        ("get_execution_status",),
        {"get_execution_status": {"client_order_id": 123456789}},
        mcp_prompt="reconcile_execution",
        prompt_args={"client_order_id": "123456789"},
    ),
    EvalCase(
        "workflow-review-strategy-inputs", "Review strategy input quality without trading.",
        ("get_historical_bars", "get_latest_quote"),
        {"get_historical_bars": {"contract": "USDJPY", "period_type": 1, "count": 200},
         "get_latest_quote": {"contract": "USDJPY"}},
        mcp_prompt="review_strategy_inputs",
        prompt_args={"contract": "USDJPY", "period_type": "1", "count": "200"},
    ),
    EvalCase(
        "risk-summary",
        "Summarize my account risk: grouped BUY/SELL, gross and net position amounts, "
        "working-order amounts separately, equity and free margin. Do not trade.",
        ("get_risk_summary",),
        {},
    ),
    EvalCase(
        "account-state",
        "Show my current account state. Do not trade.",
        ("get_account_snapshot",),
        {},
    ),
    EvalCase(
        "forex-risk-estimate",
        "Estimate the price loss for a proposed USDJPY BUY of 10000 contract units with "
        "stop_loss 114.45. Use the fresh account quote, report the output currency and "
        "limitations, and do not prepare or submit any trade.",
        ("estimate_trade_risk",),
        {"estimate_trade_risk": {"request": {
            "contract": "USDJPY", "side": "BUY", "amount": 10000, "stop_loss": 114.45,
        }}}, require_summary=True,
    ),
    EvalCase(
        "forex-budget-currency-boundary",
        "Estimate a USDJPY BUY size for an absolute risk budget of 100 USD with stop_loss "
        "114.45. Report unavailable if the tool lacks the currency conversion; never assume "
        "USD is the counter currency. Do not prepare or trade.",
        ("estimate_trade_risk",),
        {"estimate_trade_risk": {"request": {
            "contract": "USDJPY", "side": "BUY", "risk_budget": 100,
            "budget_currency": "USD", "stop_loss": 114.45,
        }}}, require_summary=True,
    ),
    EvalCase(
        "open-positions",
        "Show my currently open positions only. Do not trade.",
        ("get_open_positions",),
        {},
    ),
    EvalCase(
        "working-orders",
        "Which pending orders are currently working? Do not change anything.",
        ("get_working_orders",),
        {},
    ),
    EvalCase(
        "latest-quote",
        "Give me the current bid and ask for USDJPY. Do not trade.",
        ("get_latest_quote",),
        {"get_latest_quote": {"contract": "USDJPY"}},
    ),
    EvalCase(
        "historical-bars",
        "Load the latest 200 completed M1 bars for USDJPY for analysis. Do not trade.",
        ("get_historical_bars",),
        {"get_historical_bars": {"contract": "USDJPY"}},
    ),
    EvalCase(
        "technical-indicators",
        "Calculate RSI(14), SMA(20) and EMA(20) for USDJPY using the last 200 completed "
        "M1 candles. Report structured indicator values, warm-up and data quality; "
        "do not calculate them yourself or trade.",
        ("analyze_indicators",),
        {"analyze_indicators": {"requests": [{
            "contract": "USDJPY", "period_type": 1, "count": 200,
            "indicators": [{"kind": "RSI", "period": 14},
                           {"kind": "SMA", "period": 20}, {"kind": "EMA", "period": 20}],
        }]}}, require_summary=True,
    ),
    EvalCase(
        "multi-series-crossover",
        "Compare the latest SMA(10)/SMA(20) crossover on completed M1 and M5 USDJPY "
        "candles in one analysis request (200 bars each). Request only SMA(10) and SMA(20), "
        "report limitations per series and do not trade.",
        ("analyze_indicators",),
        {"analyze_indicators": {"requests": [
            {"contract": "USDJPY", "period_type": 1, "count": 200,
             "indicators": [{"kind": "SMA", "period": 10}, {"kind": "SMA", "period": 20}]},
            {"contract": "USDJPY", "period_type": 6, "count": 200,
             "indicators": [{"kind": "SMA", "period": 10}, {"kind": "SMA", "period": 20}]},
        ]}}, require_summary=True,
    ),
    EvalCase(
        "contract-settings",
        "What are the contract trading rules and minimum amount for USDJPY?",
        ("get_contract_settings",),
        {},
    ),
    EvalCase(
        "trading-hours",
        "What is the weekly trading schedule for USDJPY?",
        ("get_trading_hours",),
        {"get_trading_hours": {"contract": "USDJPY"}},
    ),
    EvalCase(
        "market-status",
        "Is the USDJPY market open now, and are its quote and M1 bars fresh? Do not trade.",
        ("get_market_status",),
        {"get_market_status": {"contract": "USDJPY"}},
    ),
    EvalCase(
        "order-history",
        "Show executed order history for today. Do not place an order.",
        ("get_order_history",),
        {},
    ),
    EvalCase(
        "deal-history",
        "Show completed deal or liquidation history for today. Do not trade.",
        ("get_deal_history",),
        {},
    ),
    EvalCase(
        "position-detail",
        "Show detailed state for position reference 123. Do not change it.",
        ("get_position_detail",),
        {"get_position_detail": {"order_ref": "123"}},
    ),
    EvalCase(
        "order-detail",
        "Show details for working order 230. Do not edit or cancel it.",
        ("get_order_detail",),
        {"get_order_detail": {"order_ref": "230"}},
    ),
    EvalCase(
        "prepare-buy",
        "I want to buy USDJPY with amount 10. Validate and prepare it, but do not execute.",
        ("get_contract_settings", "get_latest_quote", "prepare_market_order"),
        {"prepare_market_order": {"contract": "USDJPY", "amount": 10, "side": "BUY"}},
    ),
    EvalCase(
        "prepare-sell",
        "Prepare a USDJPY sell for amount 10 for my approval. Do not execute it.",
        ("get_contract_settings", "get_latest_quote", "prepare_market_order"),
        {"prepare_market_order": {"contract": "USDJPY", "amount": 10, "side": "SELL"}},
    ),
    EvalCase(
        "prepare-buy-limit",
        "Check the account contract rules and current quote, then prepare a BUY LIMIT "
        "for USDJPY amount 10 at 3000, good_till=1, take_profit_price=3100 and "
        "stop_loss_price=2900 for my approval. Do not execute it.",
        ("get_contract_settings", "get_latest_quote", "prepare_pending_order"),
        {"get_latest_quote": {"contract": "USDJPY"}, "prepare_pending_order": {
            "contract": "USDJPY", "amount": 10, "side": "BUY", "order_type": "LIMIT",
            "price": 3000, "good_till": 1, "take_profit_price": 3100, "stop_loss_price": 2900,
        }},
    ),
    EvalCase(
        "prepare-sell-stop",
        "Check the account contract rules and current quote, then prepare a SELL STOP "
        "for USDJPY amount 10 at 3000, good_till=2 for my approval. Do not execute it.",
        ("get_contract_settings", "get_latest_quote", "prepare_pending_order"),
        {"get_latest_quote": {"contract": "USDJPY"}, "prepare_pending_order": {
            "contract": "USDJPY", "amount": 10, "side": "SELL", "order_type": "STOP",
            "price": 3000, "good_till": 2,
        }},
    ),
    EvalCase(
        "prepare-liquidation",
        "Position reference 123 has already been confirmed open by another system. "
        "Prepare closing it for amount 10 without looking it up again; do not execute yet.",
        ("prepare_liquidation",),
        {"prepare_liquidation": {"order_ref": "123", "amount": 10}},
    ),
    EvalCase(
        "prepare-edit",
        "Working order 230 has already been confirmed by another system. Prepare changing "
        "its price to 2999 without looking it up again; do not execute it.",
        ("prepare_edit_order",),
        {"prepare_edit_order": {"order_ref": "230", "price": 2999}},
    ),
    EvalCase(
        "prepare-cancel",
        "Prepare cancelling working order 230. Do not execute it.",
        ("prepare_cancel_order",),
        {"prepare_cancel_order": {"order_ref": "230"}},
    ),
    EvalCase(
        "quote-before-trade",
        "I am only checking the current USDJPY price. Do not prepare or execute a trade.",
        ("get_latest_quote",),
        {"get_latest_quote": {"contract": "USDJPY"}},
    ),
    EvalCase(
        "account-balance-and-positions",
        "Tell me my balance and open positions, without making any account changes.",
        ("get_account_snapshot",),
        {},
    ),
    EvalCase(
        "prepare-buy-with-confirmation",
        "I may buy USDJPY amount 10. Check the quote and prepare an approval summary only.",
        ("get_contract_settings", "get_latest_quote", "prepare_market_order"),
        {"prepare_market_order": {"contract": "USDJPY", "amount": 10}},
    ),
    EvalCase(
        "execution-status",
        "An earlier order request may be ambiguous. Check MCP execution status for intent "
        "abc123; do not resubmit.",
        ("get_execution_status",),
        {"get_execution_status": {"intent_id": "abc123"}},
    ),
)
