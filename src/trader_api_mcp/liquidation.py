"""Validate a requested reduction and distinguish account state from execution proof."""

from __future__ import annotations

import time
from collections.abc import Awaitable, Callable
from datetime import datetime
from decimal import Decimal, InvalidOperation
from typing import Any

from trader_api_examples.api import ApiError, _record_ref

from .models import ExecutionResult, ExecutionState, OrderIntent, PositionReduction
from .position_protection import position_identity, protection_reference

ReadPosition = Callable[[str], Awaitable[dict[str, Any] | None]]
ReadPositions = Callable[[], Awaitable[list[dict[str, Any]]]]
ReadRecord = Callable[[str, dict[str, str]], Awaitable[Any]]


def reduction_evidence(reduction: PositionReduction) -> dict[str, Any]:
    return {
        **reduction.model_dump(), "status": "UNKNOWN", "observed_remaining_amount": None,
        "confirmed_closed_amount": None, "correlation": "NONE",
        "reason": "The original execution and remaining quantity have not both been verified.",
    }


def number(value: Any) -> Decimal:
    if type(value) not in {int, float}:
        raise ValueError("Position amounts and contract rules must be finite numbers.")
    try:
        result = Decimal(str(value))
    except InvalidOperation:
        raise ValueError("Invalid position amount or contract rule.") from None
    if not result.is_finite() or result < 0:
        raise ValueError("Position amounts and contract rules must be non-negative and finite.")
    return result


def _client_id(record: dict[str, Any], *keys: str) -> str | None:
    values = [
        record[key] for key in (keys or ("clientOrderId", "client_order_id"))
        if record.get(key) is not None
    ]
    if any(type(value) not in {str, int} for value in values):
        raise ValueError("Invalid execution client order ID.")
    ids = {str(value) for value in values}
    if len(ids) > 1 or any(not value.isdecimal() or int(value) <= 0 for value in ids):
        raise ValueError("Missing or conflicting execution client order IDs.")
    return next(iter(ids), None)


def prepare_reduction(
    detail: dict[str, Any], reference: str, amount: float, rules: dict[str, Any],
) -> PositionReduction:
    identity = position_identity(detail, reference)
    requested, prior = number(amount), number(identity["amount"])
    size = number(rules.get("contractSize"))
    minimum = number(rules.get("minTradeLot")) * size
    increment = number(rules.get("minLotIncrementUnit")) * size
    if size <= 0 or minimum <= 0 or increment <= 0:
        raise ValueError("Complete positive contract size, minimum and increment are required.")
    if requested <= 0 or requested > prior:
        raise ValueError("Close amount must be positive and no greater than the current position.")
    remainder = prior - requested
    for label, value in (("Close amount", requested), ("Remaining amount", remainder)):
        if value and (value < minimum or (value - minimum) % increment):
            raise ValueError(f"{label} does not satisfy the account minimum/increment rules.")
    return PositionReduction(
        position_ref=reference, contract=identity["contract"], side=identity["side"],
        prior_amount=float(prior), requested_close_amount=float(requested),
        expected_remaining_amount=float(remainder),
        entry_client_order_id=_client_id(detail),
    )


def matches_prior(reduction: PositionReduction, detail: dict[str, Any] | None) -> bool:
    if detail is None:
        return False
    identity = position_identity(detail, reduction.position_ref)
    return (
        identity["contract"] == reduction.contract and identity["side"] == reduction.side
        and number(identity["amount"]) == number(reduction.prior_amount)
        and _client_id(detail) == reduction.entry_client_order_id
    )


async def _remaining(
    reduction: PositionReduction, read_position: ReadPosition, read_positions: ReadPositions,
) -> Decimal | None:
    detail = await read_position(reduction.position_ref)
    records = await read_positions()
    # Validate all records before using absence as evidence from an account-wide read.
    references = [_record_ref(record) for record in records]
    if None in references or len(set(references)) != len(references):
        raise ApiError("Position snapshot contains missing or duplicate references.")
    for record in records:
        if (
            not isinstance(record.get("contract"), str) or not record["contract"].strip()
            or type(record.get("buySell")) is not bool or number(record.get("amount")) <= 0
        ):
            raise ApiError("Position snapshot has incomplete identity or amount fields.")
    matching = [record for record in records if _record_ref(record) == reduction.position_ref]
    if detail is None:
        return Decimal(0) if not matching else None
    identity = position_identity(detail, reduction.position_ref)
    if (
        identity["contract"] != reduction.contract or identity["side"] != reduction.side
        or _client_id(detail) != reduction.entry_client_order_id
    ):
        raise ValueError("The original position identity has changed.")
    if not matching:
        return None
    snapshot = matching[0]
    snapshot_client_id = _client_id(snapshot)
    if snapshot_client_id is not None and snapshot_client_id != reduction.entry_client_order_id:
        raise ValueError("The position snapshot has a conflicting entry client order ID.")
    if (
        snapshot["contract"].strip().upper() != reduction.contract
        or snapshot["buySell"] is not (reduction.side == "BUY")
        or number(snapshot["amount"]) != number(identity["amount"])
    ):
        return None
    return number(identity["amount"])


def _closing_reference(detail: Any, reduction: PositionReduction) -> str | None:
    if not isinstance(detail, dict):
        return None
    original_buy = reduction.side == "BUY"
    if (
        detail.get("contractCode") != reduction.contract
        or number(detail.get("amount")) != number(reduction.requested_close_amount)
        or str(detail.get("buyOrderNo" if original_buy else "sellOrderNo"))
        != reduction.position_ref
        or _client_id(detail, "buyClientOrderId" if original_buy else "sellClientOrderId")
        not in {None, reduction.entry_client_order_id}
    ):
        return None
    closing = detail.get("sellOrderNo" if original_buy else "buyOrderNo")
    reference = protection_reference(closing)
    return reference if reference != reduction.position_ref else None


def _within_submission(detail: dict[str, Any], reduction: PositionReduction,
                       result: ExecutionResult, deadline: float) -> bool:
    started = result.details.get("submission_started_at_ms")
    timestamp = detail.get("sellExecutedTime" if reduction.side == "BUY" else "buyExecutedTime")
    if type(started) is not int or started <= 0 or not isinstance(timestamp, str):
        return False
    try:
        executed = datetime.fromisoformat(timestamp)
        if executed.tzinfo is None:
            return False
        # Published execution timestamps have second precision; compare in that resolution.
        return started // 1000 <= executed.timestamp() <= min(deadline, time.time() + 1)
    except (ValueError, OverflowError):
        return False


async def _correlated_reference(
    intent: OrderIntent, result: ExecutionResult, reduction: PositionReduction, read: ReadRecord,
) -> tuple[str | None, str]:
    closing_id_key = "sellClientOrderId" if reduction.side == "BUY" else "buyClientOrderId"
    requested_id = str(result.client_order_id)
    if result.reference:
        detail = await read("getLiquidationDetail", {"ref": result.reference})
        if (
            _closing_reference(detail, reduction)
            and _client_id(detail, closing_id_key) in {None, requested_id}
        ):
            return result.reference, "RESPONSE_REFERENCE"
        return None, "NONE"
    payload = await read("getLiquidationToday", {})
    if not isinstance(payload, dict) or not isinstance(payload.get("liquidations"), list):
        raise ApiError("Liquidation snapshot has an unexpected shape.")
    candidates = payload["liquidations"]
    if any(not isinstance(item, dict) for item in candidates):
        raise ApiError("Liquidation snapshot contains invalid records.")
    candidates = [item for item in candidates if str(item.get("origRef")) == intent.order_ref]
    if len(candidates) > 20:
        raise ApiError("Too many liquidation candidates; manual review is required.")
    matches = []
    for item in candidates:
        if (
            _client_id(item, "origClientOrderId") not in {None, reduction.entry_client_order_id}
            or _client_id(item, "liqClientOrderId") not in {None, requested_id}
        ):
            continue
        reference = protection_reference(item.get("liqRef"))
        if reference is None:
            raise ApiError("Liquidation record has no reliable reference.")
        detail = await read("getLiquidationDetail", {"ref": reference})
        closing = _closing_reference(detail, reduction)
        if closing is None or not _within_submission(detail, reduction, result, intent.expires_at):
            continue
        # Closing deal references are not executed pending-order references.
        if _client_id(detail, closing_id_key) == requested_id:
            matches.append(reference)
    if len(matches) > 1:
        raise ApiError("Multiple executions match the reduction; manual review is required.")
    return (matches[0], "LIQUIDATION_CLIENT_ID") if matches else (None, "NONE")


async def reconcile_liquidation(
    intent: OrderIntent, result: ExecutionResult, read_position: ReadPosition,
    read_positions: ReadPositions, read: ReadRecord,
) -> ExecutionResult:
    reduction = intent.position_reduction
    if reduction is None:
        return result.model_copy(update={
            "next_safe_action": "MANUAL_REVIEW",
            "message": "Legacy liquidation has no saved original position; do not resubmit.",
        })
    evidence = reduction_evidence(reduction)
    try:
        remaining = await _remaining(reduction, read_position, read_positions)
        evidence["observed_remaining_amount"] = float(remaining) if remaining is not None else None
        reference, correlation = await _correlated_reference(intent, result, reduction, read)
        evidence["correlation"] = correlation
        if reference is not None and remaining is not None:
            repeated = await _remaining(reduction, read_position, read_positions)
            evidence["observed_remaining_amount"] = (
                float(repeated) if repeated is not None else None
            )
            if remaining == repeated == number(reduction.expected_remaining_amount):
                evidence.update(
                    status="VERIFIED", confirmed_closed_amount=intent.amount,
                    reason="Original execution and requested remainder match independent reads.",
                )
                return result.model_copy(update={
                    "state": ExecutionState.EXECUTED, "reference": reference,
                    "reconciled": True, "confirmation_evidence": "MATCHED_POSITION_REDUCTION",
                    "message": "Original execution and requested position reduction confirmed.",
                    "details": dict(result.details, position_reduction=evidence),
                })
            if repeated is not None and repeated not in {
                number(reduction.prior_amount), number(reduction.expected_remaining_amount),
            }:
                evidence.update(status="MISMATCH", reason="Current quantity differs from the plan.")
                result = result.model_copy(update={"next_safe_action": "MANUAL_REVIEW"})
    except ValueError:
        # Malformed records and changed identities cannot prove ownership of a reduction.
        evidence.update(
            status="UNVERIFIED", reason="Position or execution identity is unavailable.",
        )
        result = result.model_copy(update={"next_safe_action": "MANUAL_REVIEW"})
    return result.model_copy(update={
        "message": (
            "Position state or original execution is not yet confirmed. "
            "Check this same intent; do not submit another liquidation."
        ),
        "details": dict(result.details, position_reduction=evidence),
    })
