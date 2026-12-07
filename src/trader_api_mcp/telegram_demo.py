"""Telegram long-polling demo host for the local Trader API MCP server.

This is intentionally a demo host, not a production Telegram service. Telegram
is the chat and approval surface; the local MCP server remains responsible for
tool validation, execution policy, and reconciliation.
"""

from __future__ import annotations

import asyncio
import json
import os
import secrets
import sys
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from dotenv import load_dotenv
from mcp import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client

from .chat import (
    ChatLanguage,
    approval_markup,
    approval_text,
    assistant_html,
    assistant_instructions,
    blocked_text,
    callback_status,
    detect_language,
    execution_summary,
    help_text,
    language_from_locale,
    model_tool_output,
    permits_trade_preparation,
    plain_text,
    response_text,
    status_text,
    tool_selection_block_reason,
)
from .chat_policy import ORDER_FORM_TOOLS
from .client_consent import ReviewedIntentConsent
from .models import OrderIntent

ROOT = Path(__file__).resolve().parents[2]
MAX_ROUNDS = 5
TELEGRAM_MESSAGE_LIMIT = 3900
EXECUTION_TOOLS = {
    "prepare_market_order": "execute_market_order",
    "prepare_pending_order": "execute_pending_order",
    "prepare_liquidation": "execute_liquidation",
    "prepare_edit_order": "execute_edit_order",
    "prepare_cancel_order": "execute_cancel_order",
    "prepare_position_protection": "execute_position_protection",
}


class TelegramDemoError(RuntimeError):
    """Raised when the demo host configuration or transport is invalid."""


def parse_allowed_user_ids(value: str) -> frozenset[int]:
    """Parse the private Telegram user allowlist without exposing credentials."""

    result: set[int] = set()
    for item in value.split(","):
        item = item.strip()
        if not item:
            continue
        try:
            result.add(int(item))
        except ValueError as error:
            raise TelegramDemoError("TELEGRAM_ALLOWED_USER_IDS must contain numeric IDs") from error
    if not result:
        raise TelegramDemoError("TELEGRAM_ALLOWED_USER_IDS must contain at least one user ID")
    return frozenset(result)


def _api_endpoint(base_url: str) -> str:
    return f"{base_url.rstrip('/')}/responses"


def _model_request(
    endpoint: str,
    api_key: str,
    model: str,
    instructions: str,
    user_prompt: str,
    tools: list[dict[str, Any]],
    reasoning_effort: str,
) -> dict[str, Any]:
    body_data: dict[str, Any] = {
        "model": model,
        "input": [
            {"role": "system", "content": instructions},
            {"role": "user", "content": user_prompt},
        ],
        "tools": tools,
    }
    if reasoning_effort:
        body_data["reasoning"] = {"effort": reasoning_effort}
    return _post_model(endpoint, api_key, body_data, "model request")


def _continuation_request(
    endpoint: str,
    api_key: str,
    model: str,
    instructions: str,
    input_items: list[dict[str, Any]],
    tools: list[dict[str, Any]],
    reasoning_effort: str,
) -> dict[str, Any]:
    body_data: dict[str, Any] = {
        "model": model,
        "instructions": instructions,
        "input": input_items,
        "tools": tools,
    }
    if reasoning_effort:
        body_data["reasoning"] = {"effort": reasoning_effort}
    return _post_model(endpoint, api_key, body_data, "model continuation")


def _post_model(
    endpoint: str, api_key: str, body_data: dict[str, Any], operation: str
) -> dict[str, Any]:
    request = urllib.request.Request(
        endpoint,
        data=json.dumps(body_data).encode("utf-8"),
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
            "User-Agent": "mft-trader-api-mcp-telegram-demo",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=90) as response:
            payload = json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as error:
        raise TelegramDemoError(f"{operation} failed with HTTP {error.code}") from error
    except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as error:
        raise TelegramDemoError(f"{operation} failed: {type(error).__name__}") from error
    if not isinstance(payload, dict):
        raise TelegramDemoError(f"{operation} returned an unexpected response")
    return payload


def _tool_definitions(listed: Any) -> list[dict[str, Any]]:
    return [
        {
            "type": "function",
            "name": tool.name,
            "description": tool.description or "",
            "parameters": tool.inputSchema,
        }
        for tool in listed.tools
        if tool.name not in ORDER_FORM_TOOLS
    ]


def _selected_tools(response: dict[str, Any]) -> list[tuple[str, dict[str, Any], str | None]]:
    calls = [
        item
        for item in response.get("output", [])
        if isinstance(item, dict) and item.get("type") == "function_call"
    ]
    selected: list[tuple[str, dict[str, Any], str | None]] = []
    for call in calls:
        name = call.get("name")
        raw_arguments = call.get("arguments", "{}")
        try:
            arguments = (
                json.loads(raw_arguments) if isinstance(raw_arguments, str) else raw_arguments
            )
        except json.JSONDecodeError:
            arguments = {}
        call_id = call.get("call_id")
        if isinstance(name, str) and isinstance(arguments, dict):
            selected.append((name, arguments, call_id if isinstance(call_id, str) else None))
    return selected


class TelegramAPI:
    """Small stdlib-only Telegram Bot API client for the local demo."""

    def __init__(self, token: str) -> None:
        self._url = f"https://api.telegram.org/bot{token}"

    def _request(self, method: str, payload: dict[str, Any]) -> Any:
        request = urllib.request.Request(
            f"{self._url}/{method}",
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(
                request, timeout=payload.get("timeout", 60) + 10
            ) as response:
                body = json.loads(response.read().decode("utf-8"))
        except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as error:
            raise TelegramDemoError(f"Telegram {method} transport failed") from error
        if not isinstance(body, dict) or body.get("ok") is not True:
            raise TelegramDemoError(f"Telegram {method} returned an error")
        return body.get("result")

    async def updates(self, offset: int, timeout: int) -> list[dict[str, Any]]:
        result = await asyncio.to_thread(
            self._request, "getUpdates", {"offset": offset, "timeout": timeout}
        )
        return (
            [item for item in result if isinstance(item, dict)]
            if isinstance(result, list)
            else []
        )

    async def send_message(
        self,
        chat_id: int,
        text: str,
        reply_markup: dict[str, Any] | None = None,
        parse_mode: str | None = None,
    ) -> int:
        if parse_mode == "HTML" and len(text) > TELEGRAM_MESSAGE_LIMIT:
            text = plain_text(text)
            parse_mode = None
        first_message_id: int | None = None
        for start in range(0, len(text), TELEGRAM_MESSAGE_LIMIT):
            payload: dict[str, Any] = {
                "chat_id": chat_id,
                "text": text[start : start + TELEGRAM_MESSAGE_LIMIT],
            }
            if reply_markup is not None and start == 0:
                payload["reply_markup"] = reply_markup
            if parse_mode is not None:
                payload["parse_mode"] = parse_mode
            result = await asyncio.to_thread(self._request, "sendMessage", payload)
            if start == 0:
                message_id = result.get("message_id") if isinstance(result, dict) else None
                if type(message_id) is not int or message_id <= 0:
                    raise TelegramDemoError("Telegram sendMessage did not return a message ID")
                first_message_id = message_id
        if first_message_id is None:
            raise TelegramDemoError("Cannot send an empty Telegram message")
        return first_message_id

    async def answer_callback(self, callback_id: str, text: str) -> None:
        await asyncio.to_thread(
            self._request,
            "answerCallbackQuery",
            {"callback_query_id": callback_id, "text": text},
        )


@dataclass
class PendingApproval:
    chat_id: int
    user_id: int
    execute_tool: str
    intent_id: str
    confirmation_token: str
    conversation: list[dict[str, Any]]
    created_at: float
    language: ChatLanguage
    prepared_intent: OrderIntent
    message_id: int | None = None


class TelegramDemoHost:
    def __init__(
        self, session: ClientSession, api: TelegramAPI, *, consent: ReviewedIntentConsent,
    ) -> None:
        self.session = session
        self.telegram = api
        self.consent = consent
        self.pending: dict[str, PendingApproval] = {}

        self.model = os.getenv("MCP_AI_MODEL", "").strip()
        self.api_key = os.getenv("OPENAI_API_KEY", "").strip()
        self.endpoint = _api_endpoint(os.getenv("MCP_AI_BASE_URL", "").strip())
        self.reasoning_effort = os.getenv("MCP_AI_REASONING_EFFORT", "").strip().lower()
        self.allowed_users = parse_allowed_user_ids(
            os.getenv("TELEGRAM_ALLOWED_USER_IDS", "")
        )
        try:
            self.approval_ttl = float(os.getenv("TELEGRAM_APPROVAL_TTL_SECONDS", "120"))
        except ValueError as error:
            raise TelegramDemoError("TELEGRAM_APPROVAL_TTL_SECONDS must be a number") from error
        if self.approval_ttl <= 0:
            raise TelegramDemoError("TELEGRAM_APPROVAL_TTL_SECONDS must be greater than zero")
        self.tools: list[dict[str, Any]] = []
        self.languages: dict[int, ChatLanguage] = {}

    async def initialize(self) -> None:
        listed = await self.session.list_tools()
        self.tools = _tool_definitions(listed)
        if not self.model or not self.api_key or not os.getenv("MCP_AI_BASE_URL", "").strip():
            raise TelegramDemoError(
                "MCP_AI_MODEL, MCP_AI_BASE_URL, and OPENAI_API_KEY are required"
            )

    async def handle_update(self, update: dict[str, Any]) -> None:
        callback = update.get("callback_query")
        if isinstance(callback, dict):
            await self._handle_callback(callback)
            return
        message = update.get("message")
        if not isinstance(message, dict):
            return
        sender = message.get("from", {})
        chat = message.get("chat", {})
        user_id = sender.get("id")
        chat_id = chat.get("id")
        if not isinstance(user_id, int) or not isinstance(chat_id, int):
            return
        if user_id not in self.allowed_users or chat.get("type") != "private":
            return
        text = message.get("text")
        if not isinstance(text, str) or not text.strip():
            return
        if text.strip() in {"/start", "/help"}:
            language = self.languages.get(
                user_id, language_from_locale(sender.get("language_code"))
            )
            await self.telegram.send_message(chat_id, help_text(language))
            return
        await self._handle_prompt(chat_id, user_id, text.strip())

    async def _handle_prompt(self, chat_id: int, user_id: int, prompt: str) -> None:
        language = detect_language(prompt)
        self.languages[user_id] = language
        if any(item.chat_id == chat_id for item in self.pending.values()):
            await self.telegram.send_message(
                chat_id, status_text("pending", language)
            )
            return
        try:
            response = await asyncio.to_thread(
                _model_request,
                self.endpoint,
                self.api_key,
                self.model,
                assistant_instructions(language),
                prompt,
                self.tools,
                self.reasoning_effort,
            )
            conversation: list[dict[str, Any]] = [{"role": "user", "content": prompt}]
            await self._continue_until_answer(
                chat_id,
                user_id,
                response,
                conversation,
                language,
                permits_trade_preparation(prompt),
            )
        except TelegramDemoError as error:
            await self.telegram.send_message(chat_id, blocked_text("demo", error, language))

    async def _continue_until_answer(
        self,
        chat_id: int,
        user_id: int,
        response: dict[str, Any],
        conversation: list[dict[str, Any]],
        language: ChatLanguage,
        allow_preparation: bool,
    ) -> None:
        for _ in range(MAX_ROUNDS):
            selected = _selected_tools(response)
            if not selected:
                message = response_text(response) or status_text("no_answer", language)
                await self.telegram.send_message(
                    chat_id, assistant_html(message), parse_mode="HTML"
                )
                return
            conversation.extend(
                item
                for item in response.get("output", [])
                if isinstance(item, dict) and item.get("type") == "function_call"
            )
            outputs: list[dict[str, str]] = []
            prepared: dict[str, Any] | None = None
            selection_reason = tool_selection_block_reason(
                [name for name, _, _ in selected], allow_preparation
            )
            if selection_reason is not None:
                raise TelegramDemoError(selection_reason)
            for name, arguments, call_id in selected:
                result = await self.session.call_tool(name, arguments)
                payload = (
                    result.structuredContent
                    if not result.isError
                    else {"error": "MCP tool failed"}
                )
                if name in EXECUTION_TOOLS and not result.isError:
                    if not isinstance(payload, dict) or not payload.get("confirmation_token"):
                        raise TelegramDemoError("Preparation did not return a confirmation token")
                    prepared = payload
                    pending_id = secrets.token_urlsafe(24)
                    pending = PendingApproval(
                        chat_id=chat_id,
                        user_id=user_id,
                        execute_tool=EXECUTION_TOOLS[name],
                        intent_id=str(payload["intent_id"]),
                        confirmation_token=str(payload["confirmation_token"]),
                        conversation=conversation.copy(),
                        created_at=time.time(),
                        language=language,
                        prepared_intent=OrderIntent.model_validate(payload),
                    )
                    self.pending[pending_id] = pending
                if call_id is not None:
                    outputs.append(
                        {
                            "type": "function_call_output",
                            "call_id": call_id,
                            "output": json.dumps(model_tool_output(payload), default=str),
                        }
                    )
            conversation.extend(outputs)
            if prepared is not None:
                pending = self.pending[pending_id]
                pending.conversation = conversation.copy()
                try:
                    message_id = await self.telegram.send_message(
                        chat_id,
                        approval_text(prepared, language),
                        approval_markup(pending_id, language),
                        parse_mode="HTML",
                    )
                    if type(message_id) is not int or message_id <= 0:
                        raise TelegramDemoError("Approval message ID could not be verified")
                    pending.message_id = message_id
                finally:
                    if pending.message_id is None:
                        self.pending.pop(pending_id, None)
                return
            response = await asyncio.to_thread(
                _continuation_request,
                self.endpoint,
                self.api_key,
                self.model,
                assistant_instructions(language),
                conversation,
                self.tools,
                self.reasoning_effort,
            )
        raise TelegramDemoError("The model workflow exceeded the demo step limit")

    async def _handle_callback(self, callback: dict[str, Any]) -> None:
        callback_id = callback.get("id")
        sender = callback.get("from", {})
        message = callback.get("message", {})
        user_id = sender.get("id")
        chat_id = message.get("chat", {}).get("id")
        message_id = message.get("message_id")
        data = callback.get("data", "")
        if (
            not isinstance(callback_id, str)
            or not isinstance(user_id, int)
            or not isinstance(chat_id, int)
        ):
            return
        if user_id not in self.allowed_users or not isinstance(data, str) or ":" not in data:
            return
        action, pending_id = data.split(":", 1)
        pending = self.pending.get(pending_id)
        callback_language = pending.language if pending is not None else "en"
        await self.telegram.answer_callback(
            callback_id, callback_status("processing", callback_language)
        )
        if (pending is None or pending.user_id != user_id or pending.chat_id != chat_id
                or type(message_id) is not int or pending.message_id != message_id):
            await self.telegram.send_message(
                chat_id, status_text("invalid_approval", callback_language)
            )
            return
        if (time.time() - pending.created_at > self.approval_ttl
                or pending.prepared_intent.expires_at <= time.time()):
            del self.pending[pending_id]
            await self.telegram.send_message(
                chat_id, status_text("expired", pending.language)
            )
            return
        del self.pending[pending_id]
        if action == "reject":
            await self.telegram.send_message(chat_id, status_text("rejected", pending.language))
            return
        if action != "approve":
            return
        try:
            approval = (
                "The user explicitly approved the exact prepared intent. "
                "Execute it now using the prepared intent. The host will supply "
                "the confirmation token privately."
            )
            conversation = pending.conversation + [{"role": "user", "content": approval}]
            response = await asyncio.to_thread(
                _continuation_request,
                self.endpoint,
                self.api_key,
                self.model,
                assistant_instructions(pending.language),
                conversation,
                self.tools,
                self.reasoning_effort,
            )
            selected = _selected_tools(response)
            if len(selected) != 1 or selected[0][0] != pending.execute_tool:
                raise TelegramDemoError("The model did not select the approved execution tool")
            # This branch is reached only from the allowlisted user's exact approval button.
            try:
                self.consent.record(pending.prepared_intent)
            except ValueError as error:
                raise TelegramDemoError(
                    "Approval expired; prepare and review a new operation"
                ) from error
            result = await self.session.call_tool(
                pending.execute_tool,
                {
                    "intent_id": pending.intent_id,
                    "confirmation_token": pending.confirmation_token,
                    "approved": True,
                },
            )
            payload = (
                result.structuredContent
                if not result.isError
                else {
                    "state": "UNKNOWN",
                    "message": "MCP execution returned an error.",
                }
            )
            await self.telegram.send_message(
                chat_id,
                execution_summary(payload if isinstance(payload, dict) else {}, pending.language),
                parse_mode="HTML",
            )
        except TelegramDemoError as error:
            await self.telegram.send_message(
                chat_id, blocked_text("execution", error, pending.language)
            )
        finally:
            self.consent.clear()


async def run() -> None:
    load_dotenv(ROOT / ".env")
    if os.getenv("MCP_AI_WIRE_API", "responses").strip().lower() != "responses":
        raise TelegramDemoError("Telegram demo currently requires MCP_AI_WIRE_API=responses")
    token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    if not token:
        raise TelegramDemoError("TELEGRAM_BOT_TOKEN is required")
    api = TelegramAPI(token)
    environment = os.environ.copy()
    environment["PYTHONPATH"] = str(ROOT / "src")
    server = StdioServerParameters(
        command=sys.executable,
        args=["-m", "trader_api_mcp.server"],
        cwd=ROOT,
        env=environment,
    )
    try:
        timeout = int(os.getenv("TELEGRAM_POLL_TIMEOUT_SECONDS", "25"))
    except ValueError as error:
        raise TelegramDemoError("TELEGRAM_POLL_TIMEOUT_SECONDS must be an integer") from error
    if not 1 <= timeout <= 50:
        raise TelegramDemoError("TELEGRAM_POLL_TIMEOUT_SECONDS must be between 1 and 50")
    offset = 0
    consent = ReviewedIntentConsent()
    async with stdio_client(server) as (read, write), ClientSession(
        read, write, elicitation_callback=consent,
    ) as session:
        await session.initialize()
        host = TelegramDemoHost(session, api, consent=consent)
        await host.initialize()
        print("Telegram MCP demo is running. Press Ctrl+C to stop.", flush=True)
        while True:
            for update in await api.updates(offset, timeout):
                update_id = update.get("update_id")
                if isinstance(update_id, int):
                    offset = max(offset, update_id + 1)
                try:
                    await host.handle_update(update)
                except TelegramDemoError as error:
                    print(f"UPDATE_ERROR type={type(error).__name__}", file=sys.stderr, flush=True)
                except Exception as error:  # pragma: no cover - transport safety boundary
                    print(f"UPDATE_ERROR type={type(error).__name__}", file=sys.stderr, flush=True)


def main() -> None:
    try:
        asyncio.run(run())
    except KeyboardInterrupt:
        print("Telegram MCP demo stopped.", flush=True)
    except TelegramDemoError as error:
        raise SystemExit(f"Telegram demo blocked: {error}") from error


if __name__ == "__main__":
    main()
