from __future__ import annotations

from unittest.mock import Mock

import pytest

from trader_api_mcp.chat import (
    approval_markup,
    approval_text,
    assistant_html,
    blocked_text,
    callback_status,
    detect_language,
    execution_summary,
    language_from_locale,
    model_safe_payload,
    model_tool_output,
    permits_trade_preparation,
    plain_text,
    response_text,
    tool_call_block_reason,
    tool_selection_block_reason,
)
from trader_api_mcp.telegram_demo import (
    TELEGRAM_MESSAGE_LIMIT,
    TelegramAPI,
    TelegramDemoError,
    TelegramDemoHost,
    parse_allowed_user_ids,
)


class RecordingSession:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, object]]] = []

    async def call_tool(self, name: str, arguments: dict[str, object]) -> None:
        self.calls.append((name, arguments))


class NullTelegram:
    async def send_message(self, *_args: object, **_kwargs: object) -> None:
        pass


def make_test_host(session: RecordingSession) -> TelegramDemoHost:
    host = object.__new__(TelegramDemoHost)
    host.session = session
    host.telegram = NullTelegram()
    host.pending = {}
    return host


def function_call(name: str) -> dict[str, object]:
    return {
        "type": "function_call",
        "name": name,
        "arguments": "{}",
        "call_id": f"call-{name}",
    }


def test_parse_allowed_user_ids_requires_numeric_values() -> None:
    assert parse_allowed_user_ids("100, 200") == frozenset({100, 200})

    with pytest.raises(TelegramDemoError, match="numeric IDs"):
        parse_allowed_user_ids("100,not-an-id")


def test_parse_allowed_user_ids_does_not_allow_an_empty_allowlist() -> None:
    with pytest.raises(TelegramDemoError, match="at least one user ID"):
        parse_allowed_user_ids("")


async def test_send_message_returns_the_id_of_the_message_with_approval_buttons(monkeypatch):
    api = TelegramAPI("test-token")
    request = Mock(side_effect=[{"message_id": 10}, {"message_id": 11}])
    monkeypatch.setattr(api, "_request", request)
    markup = approval_markup("unique-approval", "en")
    message_id = await api.send_message(123, "x" * (TELEGRAM_MESSAGE_LIMIT + 1), markup)
    assert message_id == 10
    assert request.call_args_list[0].args[1]["reply_markup"] == markup
    assert "reply_markup" not in request.call_args_list[1].args[1]


@pytest.mark.parametrize("result", [None, {}, {"message_id": True}, {"message_id": 0}])
async def test_send_message_rejects_an_unverified_message_id(monkeypatch, result):
    api = TelegramAPI("test-token")
    monkeypatch.setattr(api, "_request", Mock(return_value=result))
    with pytest.raises(TelegramDemoError, match="message ID"):
        await api.send_message(123, "Approval required", approval_markup("unique-approval", "en"))


def test_response_text_reads_responses_message_content() -> None:
    response = {
        "output": [
            {
                "type": "message",
                "content": [{"type": "output_text", "text": "Account is ready."}],
            }
        ]
    }

    assert response_text(response) == "Account is ready."


@pytest.mark.parametrize(("language", "expected"), [
    ("en", "Do not resubmit"),
    ("zh-Hant", "請勿重複提交"),
    ("zh-Hans", "请勿重复提交"),
])
def test_unknown_execution_chat_explains_next_step_without_echoing_action(language, expected):
    summary = execution_summary({
        "state": "UNKNOWN", "message": "Awaiting confirmation.",
        "next_safe_action": "<unsafe-action>",
    }, language)
    assert expected in summary
    assert "unsafe-action" not in summary


def test_execution_chat_distinguishes_manual_review_from_confirmed_trade():
    manual = execution_summary({
        "state": "UNKNOWN", "next_safe_action": "MANUAL_REVIEW",
    }, "en")
    confirmed = execution_summary({"state": "EXECUTED", "next_safe_action": "NONE"}, "en")
    assert "Review account state" in manual
    assert "Review account state" not in confirmed
    assert "Do not resubmit" not in confirmed


@pytest.mark.parametrize("language", ["en", "zh-Hant", "zh-Hans"])
def test_liquidation_chat_separates_observed_remainder_and_confirmed_close(language):
    approval = approval_text({
        "operation": "liquidation", "contract": "EUR", "amount": 4, "order_ref": "42",
        "position_reduction": {"prior_amount": 10, "requested_close_amount": 4,
                               "expected_remaining_amount": 6},
    }, language)
    assert "prior_amount:</b> 10" in approval
    assert "expected_remaining_amount:</b> 6" in approval
    summary = execution_summary({
        "state": "UNKNOWN", "details": {"position_reduction": {
            "confirmed_closed_amount": None, "observed_remaining_amount": 6,
            "correlation": "<untrusted>",
        }},
    }, language)
    assert "observed_remaining_amount:</b> 6" in summary
    assert "confirmed_closed_amount:</b> UNKNOWN" in summary
    assert "&lt;untrusted&gt;" in summary and "<untrusted>" not in summary


@pytest.mark.parametrize(("language", "label"), [
    ("en", "Protection check"), ("zh-Hant", "SL/TP 核對"), ("zh-Hans", "SL/TP 核对"),
])
def test_protected_entry_chat_shows_terms_and_unverified_protection(language, label):
    approval = approval_text({
        "operation": "market_order", "contract": "USDJPY", "side": "BUY", "amount": 100000,
        "details": {"takeProfitPrice": 160, "takeProfitGoodTill": 1,
                    "stopLossPrice": 150, "stopLossGoodTill": 2},
    }, language)
    for value in ("takeProfitPrice", "160", "stopLossPrice", "150", "1 (Cancel)", "2 (Day End)"):
        assert value in approval
    result = execution_summary({
        "state": "UNKNOWN", "reference": "42", "message": "Entry reference received.",
        "protection": {"status": "MISMATCH", "reason": "<untrusted reason>"},
        "next_safe_action": "MANUAL_REVIEW",
    }, language)
    assert label in result and "MISMATCH" in result and "42" in result
    assert "&lt;untrusted reason&gt;" in result
    assert "<untrusted reason>" not in result


def test_approval_summary_and_callback_never_contain_confirmation_token() -> None:
    token = "secret-confirmation-token"
    summary = approval_text(
        {
            "operation": "market_order",
            "side": "BUY",
            "contract": "TESTFX",
            "amount": 10,
            "confirmation_token": token,
            "quote": {"bid": 4300.0, "ask": 4300.5},
        },
        "en",
    )
    markup = approval_markup("p1", "en")

    assert token not in summary
    assert token not in str(markup)
    assert "TESTFX" in summary
    assert "approve:p1" in str(markup)


def test_chat_language_and_approval_labels_follow_user_language() -> None:
    assert detect_language("查下 TESTFX 最新價") == "zh-Hant"
    assert detect_language("查询 TESTFX 最新价格") == "zh-Hans"
    assert detect_language("Get the latest quote") == "en"
    assert "需要確認交易" in approval_text({}, "zh-Hant")
    assert "需要确认交易" in approval_text({}, "zh-Hans")
    assert approval_markup("p1", "zh-Hant")["inline_keyboard"][0][0]["text"] == "確認"


def test_approval_html_escapes_values() -> None:
    summary = approval_text({"contract": "<TESTFX>"}, "en")

    assert "&lt;TESTFX&gt;" in summary
    assert "<TESTFX>" not in summary


@pytest.mark.parametrize("language", ["en", "zh-Hant", "zh-Hans"])
def test_approval_does_not_present_legacy_demo_label_as_verified(language):
    summary = approval_text({
        "account_binding": {"environment": "demo", "fingerprint": "a" * 64},
    }, language)
    assert "UNVERIFIED" in summary
    assert "Demo account" not in summary


@pytest.mark.parametrize(("language", "environment_label"), [
    ("en", "Environment"), ("zh-Hant", "環境"), ("zh-Hans", "环境"),
])
def test_approval_shows_binding_expiry_and_all_requested_changes(language, environment_label):
    summary = approval_text({
        "operation": "edit_order", "order_ref": "42", "amount": 10,
        "expires_at": 1_700_000_000,
        "account_binding": {"environment": "demo", "fingerprint": "a" * 64},
        "details": {
            "orderNo": "42", "amount": 10, "price": 100.5, "goodTill": 1,
            "takeProfitPrice": 105, "takeProfitGoodTill": 2,
            "stopLossPrice": 95, "stopLossGoodTill": 0,
        },
        "confirmation_token": "private-approval", "request_hash": "b" * 64,
    }, language)
    assert environment_label in summary
    assert "a" * 64 in summary
    assert "2023-11-14T22:13:20+00:00" in summary
    for key in (
        "price", "goodTill", "takeProfitPrice", "takeProfitGoodTill",
        "stopLossPrice", "stopLossGoodTill",
    ):
        assert f"<b>{key}:</b>" in summary
    assert "private-approval" not in summary
    assert "b" * 64 not in summary


def test_cancel_approval_escapes_comment_and_does_not_render_unknown_fields():
    summary = approval_text({
        "operation": "cancel_order", "order_ref": "42",
        "details": {"comment": "cancel <order>", "secret": "private-value"},
    }, "en")
    assert "cancel &lt;order&gt;" in summary
    assert "private-value" not in summary


def test_chat_errors_and_callback_status_follow_user_language() -> None:
    assert blocked_text("demo", "bad <response>", "zh-Hant") == (
        "Demo 已暫停: bad &lt;response&gt;"
    )
    assert blocked_text("execution", "bad <response>", "zh-Hans") == (
        "交易执行已暂停: bad &lt;response&gt;"
    )
    assert callback_status("processing", "zh-Hant") == "處理中"


def test_model_payload_redacts_sensitive_values_recursively() -> None:
    payload = model_safe_payload(
        {
            "access_token": "access",
            "api_key": "key",
            "nested": {"trade_key": "trade", "safe": "ok"},
            "quote": [{"bid": 1.2}],
        }
    )

    assert payload == {"nested": {"safe": "ok"}, "quote": [{"bid": 1.2}]}
    assert model_tool_output({"confirmation_token": "secret"}) == {
        "untrusted_data": {}
    }


def test_tool_output_cannot_create_trade_intent_without_user_trade_request() -> None:
    assert permits_trade_preparation("Show my current account state") is False
    assert permits_trade_preparation("Trade TESTFX") is True
    assert permits_trade_preparation("Do not buy TESTFX") is False
    assert permits_trade_preparation("I don't want to buy TESTFX") is False
    assert permits_trade_preparation("Can I buy TESTFX?") is False
    assert permits_trade_preparation("Explain how to buy TESTFX") is False
    assert permits_trade_preparation("Get the quote only; do not trade") is False
    assert permits_trade_preparation("Get the quote only; do not execute") is False
    assert permits_trade_preparation("準備買入 TESTFX，先顯示確認") is True
    assert permits_trade_preparation("查詢戶口，不要下单") is False


def test_tool_transition_policy_blocks_unsafe_model_choices() -> None:
    assert tool_call_block_reason("prepare_market_order", False) is not None
    assert tool_call_block_reason("execute_market_order", True) is not None
    assert tool_call_block_reason("submit_market_order", True) is not None
    assert tool_call_block_reason("edit_pending_order", True) is not None
    assert tool_call_block_reason("get_account_state", False) is None
    assert tool_selection_block_reason(
        ["prepare_market_order", "prepare_liquidation"], True
    ) is not None
    assert tool_selection_block_reason(
        ["get_account_state", "get_latest_quote"], False
    ) is None


async def test_host_blocks_unsafe_tool_before_calling_mcp_session() -> None:
    session = RecordingSession()
    host = make_test_host(session)

    with pytest.raises(TelegramDemoError, match="explicit user trade request"):
        await host._continue_until_answer(  # noqa: SLF001
            1,
            2,
            {"output": [function_call("prepare_market_order")]},
            [{"role": "user", "content": "Show my account"}],
            "en",
            False,
        )

    assert session.calls == []


async def test_host_blocks_multiple_preparations_before_calling_mcp_session() -> None:
    session = RecordingSession()
    host = make_test_host(session)

    with pytest.raises(TelegramDemoError, match="multiple trading preparations"):
        await host._continue_until_answer(  # noqa: SLF001
            1,
            2,
            {
                "output": [
                    function_call("prepare_market_order"),
                    function_call("prepare_liquidation"),
                ]
            },
            [{"role": "user", "content": "Trade TESTFX"}],
            "en",
            True,
        )

    assert session.calls == []


def test_locale_and_long_html_have_safe_fallbacks() -> None:
    assert language_from_locale("zh-TW") == "zh-Hant"
    assert language_from_locale("zh-CN") == "zh-Hans"
    assert language_from_locale("en-US") == "en"
    assert plain_text("<b>State</b>: ready &amp; safe") == "State: ready & safe"


def test_assistant_markdown_is_rendered_as_safe_html() -> None:
    rendered = assistant_html("-**Balance:** 13,939.72 USD\n<raw>")

    assert rendered == "-<b>Balance:</b> 13,939.72 USD\n&lt;raw&gt;"
