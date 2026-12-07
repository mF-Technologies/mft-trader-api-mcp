"""Manage prepared intent state before execution and human review."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable

from ..config import Settings
from ..liquidation import reduction_evidence
from ..models import ExecutionResult, ExecutionState, OrderIntent, ProtectionEvidence
from ..reconciliation import poll_execution
from .binding import IntentBinding
from .state import ExecutionJournal, PendingIntent


class IntentLifecycle:
    def __init__(
        self, journal: ExecutionJournal, binding: IntentBinding,
        settings: Callable[[], Settings], clock: Callable[[], float],
        new_client_id: Callable[[], int],
    ) -> None:
        self._journal = journal
        self._binding = binding
        self._settings = settings
        self._clock = clock
        self._new_client_id = new_client_id
        self._lock = asyncio.Lock()
        self.submission_in_progress: set[str] = set()
        self.reconciliation_locks: dict[str, asyncio.Lock] = {}

    def validate_dispatch_binding(self, pending: PendingIntent) -> None:
        settings = self._settings()
        settings.validate()
        if not settings.enable_trading:
            raise PermissionError("Trading tools are disabled by configuration.")
        self._binding.verify(pending, settings)

    async def reconcile(
        self, intent_id: str,
        check: Callable[[ExecutionResult, PendingIntent], Awaitable[ExecutionResult]],
        *, max_attempts: int,
    ) -> ExecutionResult:
        lock = self.reconciliation_locks.setdefault(intent_id, asyncio.Lock())
        async with lock:
            stored = self._journal.results[intent_id]
            pending = self._journal.intents.get(intent_id)
            result = self._binding.checked_result(stored, intent_id, pending, self._settings())
            if result is not stored or result.state != ExecutionState.UNKNOWN:
                return result
            if intent_id in self.submission_in_progress:
                return result
            if pending is None or pending.intent.operation not in {
                "market_order", "pending_order", "liquidation", "edit_order", "cancel_order",
                "position_protection",
            }:
                result = result.model_copy(update={
                    "next_safe_action": "MANUAL_REVIEW",
                    "last_check_error": "Prepared intent is unavailable or unsupported.",
                })
                self._journal.store_result(intent_id, result, checked=False)
                return result

            def persist_checked(current: ExecutionResult) -> None:
                verified = self._binding.checked_result(
                    current, intent_id, self._journal.intents.get(intent_id), self._settings(),
                )
                if verified is current:
                    self._journal.store_result(intent_id, current)

            return await poll_execution(
                result, lambda current: check(current, pending), persist_checked,
                max_attempts=max_attempts,
            )

    def record_submission(self, pending: PendingIntent) -> None:
        self.validate_dispatch_binding(pending)
        if self._clock() > pending.intent.expires_at:
            raise ValueError("The prepared intent has expired; prepare a new operation.")
        intent = pending.intent
        # Record uncertainty durably before any external mutation is sent.
        self._journal.store_result(intent.intent_id, ExecutionResult(
            intent_id=intent.intent_id, state=ExecutionState.UNKNOWN,
            operation=intent.operation, client_order_id=pending.client_order_id,
            message="Submission started without confirmation. Do not resubmit this operation.",
            details={
                "submission_started_at_ms": int(self._clock() * 1000),
                "position_reduction": reduction_evidence(intent.position_reduction),
            } if intent.position_reduction is not None else {},
            protection=(
                ProtectionEvidence(requested=dict(intent.details))
                if intent.operation in {"market_order", "position_protection"}
                and intent.details else None
            ),
        ), checked=False)
        self.submission_in_progress.add(intent.intent_id)

    async def save_prepared(
        self, intent: OrderIntent, client_order_id: int | None, *,
        key_by_client_order_id: bool = False,
    ) -> OrderIntent:
        async with self._lock:
            used_ids = {saved.client_order_id for saved in self._journal.intents.values()}
            used_ids.update(result.client_order_id for result in self._journal.results.values())
            if client_order_id is not None:
                for _ in range(16):
                    if client_order_id not in used_ids:
                        break
                    client_order_id = self._new_client_id()
                if client_order_id in used_ids:
                    raise ValueError(
                        "Cannot allocate a unique client order ID; try preparation later."
                    )
            pending = PendingIntent(
                intent=intent.model_copy(deep=True), client_order_id=client_order_id,
            )
            if key_by_client_order_id:
                if client_order_id is None:
                    raise ValueError("A client order ID is required for this operation.")
                pending.intent.intent_id = str(client_order_id)
            self._binding.bind(pending)
            self._binding.verify(pending, self._settings())
            self._journal.intents[pending.intent.intent_id] = pending
            self._journal.save()
        return pending.intent.model_copy(deep=True)

    def prepare_execution(
        self, intent_id: str, confirmation_token: str, approved: bool, operation: str,
    ) -> PendingIntent:
        settings = self._settings()
        settings.validate()
        if not settings.enable_trading:
            raise PermissionError("Trading tools are disabled by configuration.")
        if approved is not True:
            raise PermissionError("Explicit user approval is required before execution.")
        pending = self._journal.intents.get(intent_id)
        if pending is None or pending.intent.operation != operation:
            raise ValueError(f"{operation} intent was not found or has expired.")
        if pending.intent.intent_id != intent_id:
            raise PermissionError("The prepared intent identity does not match the journal entry.")
        if confirmation_token != pending.intent.confirmation_token:
            raise PermissionError("The confirmation token does not match the prepared operation.")
        self._binding.verify(pending, settings)
        if (pending.intent.account_binding is not None
                and pending.intent.account_binding.environment != "unverified"
                and intent_id not in self._journal.results):
            raise PermissionError(
                "Legacy approval predates the unverified account-type policy; "
                "retain the journal and prepare a new operation after review."
            )
        if intent_id not in self._journal.results and self._clock() > pending.intent.expires_at:
            self._revoke(pending)
            raise ValueError(f"{operation} intent has expired; prepare a new operation.")
        return pending

    def discard_reviewed(self, reviewed: OrderIntent) -> None:
        pending = self._journal.intents.get(reviewed.intent_id)
        if (pending is not None and reviewed.intent_id not in self._journal.results
                and pending.intent == reviewed):
            self._revoke(pending)

    def _revoke(self, pending: PendingIntent) -> None:
        intent = pending.intent
        if pending.client_order_id is not None and intent.intent_id == str(pending.client_order_id):
            # Keep the ID retired so a stale preview cannot refer to a future order.
            self._journal.store_result(intent.intent_id, ExecutionResult(
                intent_id=intent.intent_id, state=ExecutionState.REJECTED,
                operation=intent.operation, client_order_id=pending.client_order_id,
                message="The approval was revoked or expired. Nothing was submitted.",
                confirmation_evidence="LOCAL_GUARD_REJECTION",
            ))
        else:
            self._journal.intents.pop(intent.intent_id)
            self._journal.save()
