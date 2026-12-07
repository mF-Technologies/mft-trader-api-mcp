"""Bind and validate prepared execution intents against an account context."""

from __future__ import annotations

from ..approval import account_binding, approval_signature, request_hash, verify_approval
from ..config import Settings
from ..models import ExecutionResult, ExecutionState
from .state import PendingIntent


class IntentBinding:
    """Keep the original account context and intent integrity checks together."""

    def __init__(self, settings: Settings) -> None:
        self._settings = settings
        self.account = account_binding(settings)

    def bind(self, pending: PendingIntent) -> None:
        pending.intent.account_binding = self.account.model_copy(deep=True)
        pending.intent.confirmation_required = True
        pending.intent.request_hash = request_hash(pending.intent, pending.client_order_id)
        pending.approval_signature = approval_signature(
            self._settings, pending.intent, pending.client_order_id,
        )

    def verify(self, pending: PendingIntent, active_settings: Settings) -> None:
        if account_binding(active_settings) != self.account:
            raise PermissionError("The active account configuration has changed; restart safely.")
        verify_approval(
            self._settings, pending.intent, pending.client_order_id,
            pending.approval_signature,
        )

    def checked_result(
        self, result: ExecutionResult, intent_id: str, pending: PendingIntent | None,
        active_settings: Settings,
    ) -> ExecutionResult:
        """Return a redacted manual-review result when binding cannot be verified."""
        try:
            if (
                pending is None or pending.intent.intent_id != intent_id
                or result.intent_id != intent_id
            ):
                raise PermissionError("Prepared intent is unavailable or unsupported.")
            self.verify(pending, active_settings)
        except (PermissionError, ValueError):
            return result.model_copy(update={
                "state": ExecutionState.UNKNOWN, "reference": None, "reconciled": False,
                "confirmation_evidence": "NONE", "next_safe_action": "MANUAL_REVIEW",
                "retry_after_seconds": None, "last_checked_at_ms": None,
                "last_check_error": "Account or approval binding could not be verified.",
                "message": (
                    "Execution binding is unavailable or changed; review the original journal."
                ),
                "details": {}, "protection": None,
            })
        return result
