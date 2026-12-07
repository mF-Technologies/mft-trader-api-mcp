"""Channel-neutral chat policy and human-readable message rendering."""

from __future__ import annotations

import html
import re
from datetime import UTC, datetime
from typing import Any

from .chat_policy import (
    ChatLanguage as ChatLanguage,
)
from .chat_policy import (
    assistant_html as assistant_html,
)
from .chat_policy import (
    assistant_instructions as assistant_instructions,
)
from .chat_policy import (
    detect_language as detect_language,
)
from .chat_policy import (
    language_from_locale as language_from_locale,
)
from .chat_policy import (
    model_safe_payload as model_safe_payload,
)
from .chat_policy import (
    model_tool_output as model_tool_output,
)
from .chat_policy import (
    permits_trade_preparation as permits_trade_preparation,
)
from .chat_policy import (
    plain_text as plain_text,
)
from .chat_policy import (
    response_text as response_text,
)
from .chat_policy import (
    tool_call_block_reason as tool_call_block_reason,
)
from .chat_policy import (
    tool_selection_block_reason as tool_selection_block_reason,
)


def _escape(value: Any) -> str:
    return html.escape(str(value), quote=True)


def _approval_labels(language: ChatLanguage) -> tuple[str, str, str, dict[str, str]]:
    if language == "zh-Hant":
        return (
            "需要確認交易",
            "請確認以上資料後執行。",
            "帳戶類型未經核實；批准前請自行確認帳戶。",
            {
                "operation": "操作", "side": "方向", "contract": "合約", "amount": "數量",
                "order_ref": "Order reference", "execution_price_source": "價格來源",
                "bid": "Bid", "ask": "Ask",
                "account": "帳戶設定", "environment": "環境", "expires": "到期時間 (UTC)",
            },
        )
    if language == "zh-Hans":
        return (
            "需要确认交易",
            "请确认以上资料后执行。",
            "账户类型未经核实；批准前请自行确认账户。",
            {
                "operation": "操作", "side": "方向", "contract": "合约", "amount": "数量",
                "order_ref": "Order reference", "execution_price_source": "价格来源",
                "bid": "Bid", "ask": "Ask",
                "account": "账户配置", "environment": "环境", "expires": "到期时间 (UTC)",
            },
        )
    return (
        "Approval required",
        "Approve only if these details are correct.",
        "Account type is unverified; confirm the intended account before approving.",
        {
            "operation": "Operation", "side": "Side", "contract": "Contract", "amount": "Amount",
            "order_ref": "Order reference", "execution_price_source": "Price source",
            "bid": "Bid", "ask": "Ask",
            "account": "Account config", "environment": "Environment", "expires": "Expires (UTC)",
        },
    )


def approval_text(result: dict[str, Any], language: ChatLanguage) -> str:
    """Render a safe approval card; confirmation tokens are never rendered."""

    title, prompt, demo, labels = _approval_labels(language)
    lines = [f"<b>{title}</b>", ""]
    binding = result.get("account_binding")
    if isinstance(binding, dict):
        if binding.get("environment"):
            lines.append(f"<b>{labels['environment']}:</b> UNVERIFIED")
        fingerprint = binding.get("fingerprint")
        if isinstance(fingerprint, str) and re.fullmatch(r"[a-f0-9]{64}", fingerprint):
            lines.append(f"<b>{labels['account']}:</b> <code>{_escape(fingerprint)}</code>")
    for key in ("operation", "side", "contract", "amount", "order_ref", "execution_price_source"):
        value = result.get(key)
        if value not in (None, ""):
            lines.append(f"<b>{labels[key]}:</b> {_escape(value)}")
    details = result.get("details")
    reduction = result.get("position_reduction")
    if isinstance(reduction, dict):
        for key in ("prior_amount", "requested_close_amount", "expected_remaining_amount"):
            lines.append(f"<b>{key}:</b> {_escape(reduction.get(key, 'UNKNOWN'))}")
    if isinstance(details, dict):
        if result.get("operation") == "pending_order":
            order_type = {True: "LIMIT", False: "STOP"}.get(
                details["limitOrStop"], "UNKNOWN",
            ) if type(details.get("limitOrStop")) is bool else "UNKNOWN"
            lines.append(f"<b>Order type:</b> {order_type}")
            lines.append(f"<b>close:</b> {_escape(details.get('close', 'UNKNOWN'))}")
        for key in (
            "price", "amount", "goodTill", "takeProfitPrice", "takeProfitGoodTill",
            "stopLossPrice", "stopLossGoodTill", "comment",
        ):
            if key in details and not (key == "amount" and details[key] == result.get("amount")):
                value = details[key]
                if result.get("operation") in {
                    "pending_order", "market_order", "position_protection", "edit_order",
                } and (
                    key.endswith("GoodTill") or key == "goodTill"
                ):
                    durations = {0: "Friday", 1: "Cancel", 2: "Day End"}
                    duration = durations.get(value, "?") if type(value) is int else "?"
                    value = f"{value} ({duration})"
                lines.append(f"<b>{_escape(key)}:</b> {_escape(value)}")
    prior_order = result.get("prior_order")
    if isinstance(prior_order, dict):
        label = {"en": "Prior order", "zh-Hant": "原有訂單", "zh-Hans": "原有订单"}[language]
        lines.extend(["", f"<b>{label}:</b>"])
        for key in ("order_ref", "contract", "side", "amount", "client_order_id"):
            lines.append(f"<b>{key}:</b> {_escape(prior_order.get(key, 'UNREPORTED'))}")
        terms = prior_order.get("terms", {})
        if isinstance(terms, dict):
            for key, value in terms.items():
                lines.append(f"<b>{_escape(key)}:</b> {_escape(value)}")
    if result.get("operation") == "position_protection":
        prior = result.get("prior_position")
        terms = prior.get("terms", {}) if isinstance(prior, dict) else {}
        heading = {"en": "Prior protection", "zh-Hant": "原有 SL/TP", "zh-Hans": "原有 SL/TP"}
        lines.extend(["", f"<b>{heading[language]}:</b>"])
        if isinstance(prior, dict):
            for key in ("position_ref", "contract", "side", "amount", "entry_client_order_id",
                        "order_refs", "source", "checked_at_ms"):
                if key in prior:
                    lines.append(f"<b>{key}:</b> {_escape(prior[key])}")
        for prefix in ("takeProfit", "stopLoss"):
            price = terms.get(prefix + "Price") if isinstance(terms, dict) else None
            policy = terms.get(prefix + "GoodTill") if isinstance(terms, dict) else None
            label = "TP" if prefix == "takeProfit" else "SL"
            durations = {0: "Friday", 1: "Cancel", 2: "Day End"}
            old_price = "UNREPORTED" if price is None else price
            old_policy = (
                durations.get(policy, "UNREPORTED") if type(policy) is int else "UNREPORTED"
            )
            new_price = details.get(prefix + "Price") if isinstance(details, dict) else None
            new_policy = details.get(prefix + "GoodTill") if isinstance(details, dict) else None
            action = "UNCHANGED" if price == new_price and policy == new_policy else "SET/CHANGE"
            lines.append(f"{label}: {_escape(old_price)} ({_escape(old_policy)}); {action}")
    quote = result.get("quote")
    if isinstance(quote, dict):
        for key in ("bid", "ask"):
            if quote.get(key) is not None:
                lines.append(f"<b>{labels[key]}:</b> {_escape(quote[key])}")
    expiry = result.get("expires_at")
    if isinstance(expiry, (int, float)) and not isinstance(expiry, bool):
        try:
            expires = datetime.fromtimestamp(expiry, UTC).isoformat(timespec="seconds")
        except (OverflowError, OSError, ValueError):
            expires = "UNKNOWN"
        lines.append(f"<b>{labels['expires']}:</b> {_escape(expires)}")
    lines.extend(["", _escape(demo), _escape(prompt)])
    return "\n".join(lines)


def execution_summary(result: dict[str, Any], language: ChatLanguage) -> str:
    labels = {
        "en": ("Execution result", "Status", "Reference", "Reconciled"),
        "zh-Hant": ("交易結果", "狀態", "Reference", "已核對"),
        "zh-Hans": ("交易结果", "状态", "Reference", "已核对"),
    }[language]
    lines = [f"<b>{labels[0]}</b>", ""]
    lines.append(f"<b>{labels[1]}:</b> {_escape(result.get('state', 'UNKNOWN'))}")
    lines.append(_escape(result.get("message", "No execution message returned.")))
    if result.get("reference") not in (None, ""):
        lines.append(f"<b>{labels[2]}:</b> {_escape(result['reference'])}")
    if result.get("reconciled") is not None:
        lines.append(f"<b>{labels[3]}:</b> {_escape(result['reconciled'])}")
    protection = result.get("protection")
    details = result.get("details")
    reduction = details.get("position_reduction") if isinstance(details, dict) else None
    if isinstance(reduction, dict):
        for key in ("confirmed_closed_amount", "observed_remaining_amount", "correlation"):
            value = reduction.get(key)
            lines.append(f"<b>{key}:</b> {_escape(value if value is not None else 'UNKNOWN')}")
    if isinstance(protection, dict):
        label = {"en": "Protection check", "zh-Hant": "SL/TP 核對", "zh-Hans": "SL/TP 核对"}[
            language
        ]
        lines.append(f"<b>{label}:</b> {_escape(protection.get('status', 'UNKNOWN'))}")
        if protection.get("reason"):
            lines.append(_escape(protection["reason"]))
    actions = {
        "en": {
            "CHECK_EXECUTION_STATUS": "Check the same execution again later. Do not resubmit.",
            "MANUAL_REVIEW": "Review account state and the check failure before proceeding.",
            "REVIEW_REJECTION": "Review the rejection before preparing another operation.",
        },
        "zh-Hant": {
            "CHECK_EXECUTION_STATUS": "稍後再核對同一筆交易，請勿重複提交。",
            "MANUAL_REVIEW": "請先檢查帳戶狀態及核對失敗原因，再繼續操作。",
            "REVIEW_REJECTION": "請先檢查拒絕原因，再準備另一項操作。",
        },
        "zh-Hans": {
            "CHECK_EXECUTION_STATUS": "稍后再核对同一笔交易，请勿重复提交。",
            "MANUAL_REVIEW": "请先检查账户状态及核对失败原因，再继续操作。",
            "REVIEW_REJECTION": "请先检查拒绝原因，再准备另一项操作。",
        },
    }[language]
    action = result.get("next_safe_action")
    if not isinstance(action, str) or action not in actions:
        action = "CHECK_EXECUTION_STATUS" if result.get("state", "UNKNOWN") == "UNKNOWN" else "NONE"
    if action in actions:
        lines.extend(["", actions[action]])
    return "\n".join(lines)


def approval_markup(pending_id: str, language: ChatLanguage) -> dict[str, Any]:
    labels = {
        "en": ("Approve", "Reject"),
        "zh-Hant": ("確認", "拒絕"),
        "zh-Hans": ("确认", "拒绝"),
    }[language]
    return {
        "inline_keyboard": [[
            {"text": labels[0], "callback_data": f"approve:{pending_id}"},
            {"text": labels[1], "callback_data": f"reject:{pending_id}"},
        ]]
    }


def help_text(language: ChatLanguage) -> str:
    if language == "zh-Hant":
        return (
            "mFT Trader API MCP\n\n"
            "你可以查詢帳戶、報價、歷史 bars，或者準備 Demo 交易。"
            "所有交易都要先按確認。"
        )
    if language == "zh-Hans":
        return (
            "mFT Trader API MCP\n\n"
            "你可以查询账户、报价、历史 bars，或者准备 Demo 交易。"
            "所有交易都要先按确认。"
        )
    return (
        "mFT Trader API MCP\n\n"
        "Ask about account state, quotes, historical bars, or prepare a demo trade. "
        "Trading always requires confirmation."
    )


def status_text(kind: str, language: ChatLanguage) -> str:
    messages = {
        "pending": {
            "en": "Please approve or reject the pending action first.",
            "zh-Hant": "請先確認或拒絕目前待處理嘅操作。",
            "zh-Hans": "请先确认或拒绝目前待处理的操作。",
        },
        "expired": {
            "en": "This approval has expired. Prepare the action again.",
            "zh-Hant": "呢次確認已過期，請重新準備操作。",
            "zh-Hans": "这次确认已过期，请重新准备操作。",
        },
        "rejected": {
            "en": "Rejected. No trading action was sent.",
            "zh-Hant": "已拒絕，未有送出交易操作。",
            "zh-Hans": "已拒绝，没有送出交易操作。",
        },
        "invalid_approval": {
            "en": "This approval has expired or is not yours.",
            "zh-Hant": "呢次確認已過期，或者唔屬於你。",
            "zh-Hans": "这次确认已过期，或者不属于你。",
        },
        "no_answer": {
            "en": "I could not produce a chat response.",
            "zh-Hant": "我未能產生有效回覆。",
            "zh-Hans": "我未能产生有效回复。",
        },
    }
    return messages[kind][language]


def blocked_text(kind: str, error: object, language: ChatLanguage) -> str:
    labels = {
        "demo": {
            "en": "Demo blocked",
            "zh-Hant": "Demo 已暫停",
            "zh-Hans": "Demo 已暂停",
        },
        "execution": {
            "en": "Execution blocked",
            "zh-Hant": "交易執行已暫停",
            "zh-Hans": "交易执行已暂停",
        },
    }
    return f"{labels[kind][language]}: {_escape(error)}"


def callback_status(kind: str, language: ChatLanguage) -> str:
    messages = {
        "processing": {
            "en": "Processing",
            "zh-Hant": "處理中",
            "zh-Hans": "处理中",
        },
    }
    return messages[kind][language]
