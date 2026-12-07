"""Reconcile edits and cancellations against the original pending order."""

from __future__ import annotations

from collections.abc import Awaitable, Callable

from ..models import ExecutionResult, ExecutionState, PendingOrderState
from ..pending_orders import matches_edited_order, same_order
from .state import PendingIntent


async def check_pending_change(
    result: ExecutionResult,
    pending: PendingIntent,
    read_order: Callable[[str], Awaitable[tuple[PendingOrderState, str] | None]],
) -> ExecutionResult:
    intent = pending.intent
    prior = intent.prior_order
    if prior is None:
        return result.model_copy(update={
            "next_safe_action": "MANUAL_REVIEW",
            "message": "Legacy pending mutation lacks prior identity; retain the journal.",
        })
    observed = await read_order(prior.order_ref)
    if observed is None:
        return result
    current, bucket = observed
    if intent.operation == "cancel_order":
        confirmed = bucket == "cancelledOrders" and same_order(prior, current)
        evidence = "CANCELLED_ORDER_RECORD"
    else:
        receipt = result.details.get("receipt_reference") == prior.order_ref
        correlated = current.client_order_id == str(pending.client_order_id)
        # Terms alone may be an unrelated manual edit, not proof of this request.
        confirmed = (
            bucket == "workingOrders" and (receipt or correlated)
            and current.client_order_id in {prior.client_order_id, str(pending.client_order_id)}
            and matches_edited_order(prior, current, intent.details)
        )
        evidence = "MATCHED_ORDER_FIELDS"
    if not confirmed:
        return result.model_copy(update={
            "details": dict(result.details, observed_order_status=bucket),
        })
    return result.model_copy(update={
        "state": ExecutionState.EXECUTED, "reference": prior.order_ref,
        "reconciled": True, "confirmation_evidence": evidence,
        "details": dict(result.details, observed_order_status=bucket,
                        observed_order=current.model_dump(mode="json")),
        "message": (
            "The original order is confirmed cancelled; the cancellation actor is not reported."
            if intent.operation == "cancel_order" else
            "Order edit acknowledged and approved terms verified on the original working order."
        ),
    })
