from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable

from trader_api_examples.api import ApiError

from .models import ExecutionResult, ExecutionState

MAX_ATTEMPTS = 3
RETRY_DELAY_SECONDS = 1.0
READ_TIMEOUT_SECONDS = 10.0
RECHECK_AFTER_SECONDS = 30


def annotate_result(result: ExecutionResult, *, checked: bool = True) -> None:
    if checked and result.last_checked_at_ms is None:
        result.last_checked_at_ms = int(time.time() * 1000)
    if result.state == ExecutionState.EXECUTED:
        result.next_safe_action = "NONE"
        result.retry_after_seconds = None
        if not result.reconciled and result.reference:
            result.confirmation_evidence = "BACKEND_REFERENCE"
    elif result.state == ExecutionState.REJECTED:
        result.next_safe_action = "REVIEW_REJECTION"
        result.retry_after_seconds = None
        if result.confirmation_evidence != "LOCAL_GUARD_REJECTION":
            result.confirmation_evidence = "API_REJECTION"
    elif result.state == ExecutionState.UNKNOWN:
        result.retry_after_seconds = (
            None if result.next_safe_action == "MANUAL_REVIEW" else RECHECK_AFTER_SECONDS
        )


async def poll_execution(
    result: ExecutionResult,
    check: Callable[[ExecutionResult], Awaitable[ExecutionResult]],
    persist: Callable[[ExecutionResult], None],
    *,
    max_attempts: int = MAX_ATTEMPTS,
) -> ExecutionResult:
    """Perform bounded read-back only; a failed read cannot reject a submitted write."""
    for attempt in range(max_attempts):
        previous = result
        result = previous.model_copy(update={"next_safe_action": "CHECK_EXECUTION_STATUS"})
        error_message = None
        manual_review = False
        try:
            async with asyncio.timeout(READ_TIMEOUT_SECONDS):
                result = await check(result)
        except ApiError as error:
            status = error.status_code
            error_message = (
                f"Read-back failed (HTTP {status})." if status is not None else "Read-back failed."
            )
            manual_review = error.is_definitive_rejection and status != 404
        except TimeoutError:
            error_message = "Read-back timed out."
        result = result.model_copy(update={
            "last_checked_at_ms": int(time.time() * 1000),
            "reconciliation_attempts": previous.reconciliation_attempts + 1,
            "last_check_error": error_message,
        })
        if manual_review:
            result.next_safe_action = "MANUAL_REVIEW"
        annotate_result(result)
        persist(result)
        if result.state != ExecutionState.UNKNOWN or result.next_safe_action == "MANUAL_REVIEW":
            break
        if attempt + 1 < max_attempts:
            await asyncio.sleep(RETRY_DELAY_SECONDS)
    return result
