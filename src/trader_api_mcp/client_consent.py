"""Relay one exact human decision from a trusted host UI to MCP elicitation."""

from __future__ import annotations

import time
from typing import Any

from mcp import ClientSession
from mcp.shared.context import RequestContext
from mcp.types import ElicitRequestParams, ElicitResult

from .human_approval import TradeConsent, approval_message
from .models import OrderIntent


class ReviewedIntentConsent:
    """For host code only: record after a human click/console response, never a model claim."""

    def __init__(self) -> None:
        self._reviewed: OrderIntent | None = None

    def record(self, intent: OrderIntent) -> None:
        if intent.expires_at <= time.time():
            raise ValueError("The reviewed intent has expired; prepare and review a new operation.")
        self._reviewed = intent.model_copy(deep=True)

    def clear(self) -> None:
        self._reviewed = None

    async def __call__(
        self, context: RequestContext[ClientSession, Any], params: ElicitRequestParams,
    ) -> ElicitResult:
        reviewed, self._reviewed = self._reviewed, None
        request = params.model_dump(exclude_none=True)
        if (
            reviewed is None or reviewed.expires_at <= time.time()
            or request.get("mode", "form") != "form"
            or request.get("message") != approval_message(reviewed)
            or request.get("requestedSchema") != TradeConsent.model_json_schema()
        ):
            return ElicitResult(action="decline")
        return ElicitResult(action="accept", content={"approve": True})
