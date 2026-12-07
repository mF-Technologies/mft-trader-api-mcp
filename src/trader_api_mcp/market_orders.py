from __future__ import annotations

import math
import time
from typing import Any, Literal, TypeGuard, cast

from .models import OrderIntent, ProtectionEvidence, Quote


def _nonnegative_price(value: Any) -> TypeGuard[int | float]:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    try:
        return math.isfinite(value) and value >= 0
    except OverflowError:
        return False


def market_protection_fields(
    side: str, quote: Quote, take_profit_price: float | None,
    take_profit_good_till: int | None, stop_loss_price: float | None,
    stop_loss_good_till: int | None,
) -> dict[str, Any]:
    if (
        side not in {"BUY", "SELL"} or quote.freshness.status != "FRESH"
        or not math.isfinite(quote.bid) or not math.isfinite(quote.ask)
        or quote.bid <= 0 or quote.ask < quote.bid
    ):
        raise ValueError("A valid fresh per-contract bid/ask is required for market preparation.")
    fields: dict[str, Any] = {}
    for prefix, price, duration in (
        ("takeProfit", take_profit_price, take_profit_good_till),
        ("stopLoss", stop_loss_price, stop_loss_good_till),
    ):
        if duration is not None and (type(duration) is not int or duration not in {0, 1, 2}):
            raise ValueError("Protection good-till must be 0 (Friday), 1 (Cancel), or 2 (Day End).")
        if price is None:
            if duration is not None:
                raise ValueError(f"{prefix} good-till requires a corresponding price.")
            continue
        if not _nonnegative_price(price) or price <= 0:
            raise ValueError(f"{prefix} price must be a finite number greater than zero.")
        above = (side == "BUY") == (prefix == "takeProfit")
        boundary = quote.ask if above else quote.bid
        if not (price > boundary if above else price < boundary):
            direction = "above ask" if above else "below bid"
            raise ValueError(f"{prefix} price must be {direction} for this market side.")
        fields[prefix + "Price"] = price
        # Never leave broker-default expiry implicit in the approved request.
        fields[prefix + "GoodTill"] = 1 if duration is None else duration
    return fields


def assess_protection(
    requested: dict[str, Any], detail: dict[str, Any],
) -> ProtectionEvidence:
    observed: dict[str, Any] = {}
    missing: list[str] = []
    mismatched: list[str] = []
    for key, expected in requested.items():
        actual = detail.get(key)
        valid = (
            type(actual) is int and actual in {0, 1, 2}
            if key.endswith("GoodTill") else
            _nonnegative_price(actual)
        )
        if not valid:
            missing.append(key)
            continue
        observed[key] = actual
        matches = (
            actual == expected if key.endswith("GoodTill") else
            math.isclose(cast(float, actual), expected, rel_tol=0, abs_tol=1e-9)
        )
        if not matches:
            mismatched.append(key)
    status: Literal["UNKNOWN", "VERIFIED", "MISMATCH"] = (
        "MISMATCH" if mismatched else "UNKNOWN" if missing else "VERIFIED"
    )
    reason = (
        "Position protection differs from the approved request: " + ", ".join(mismatched)
        if mismatched else
        "Position detail does not establish: " + ", ".join(missing)
        if missing else "Requested protection prices and expiry policies match position detail."
    )
    return ProtectionEvidence(
        status=status, requested=requested, observed=observed,
        checked_at_ms=int(time.time() * 1000), reason=reason,
    )


def linked_protection_fields(
    order: dict[str, Any] | None, intent: OrderIntent, *,
    prefix: str, order_ref: str, position_ref: str,
) -> dict[str, Any]:
    """Read WebProxy terms only for a working order closing this exact position."""
    if not isinstance(order, dict):
        return {}
    reference = order.get("ref")
    amount = order.get("amount")
    price = order.get("requestPrice")
    duration = order.get("good")
    contract = order.get("contract")
    if (
        type(reference) not in {int, str} or str(reference) != order_ref
        or not isinstance(contract, str) or contract.upper() != intent.contract
        or type(order.get("buyOrSell")) is not bool
        or order["buyOrSell"] is (intent.side == "BUY")
        or not _nonnegative_price(amount) or amount <= 0
        or not math.isclose(amount, intent.amount, rel_tol=0, abs_tol=1e-9)
    ):
        return {}
    # liqList is the API's position-reference|quantity association, not an order ID.
    linkage = order.get("liqList")
    if not isinstance(linkage, str):
        return {}
    parts = linkage.removesuffix(",").split("|")
    if len(parts) != 2 or parts[0] != position_ref:
        return {}
    try:
        linked_amount = float(parts[1])
    except ValueError:
        return {}
    if not math.isfinite(linked_amount) or not math.isclose(
        linked_amount, intent.amount, rel_tol=0, abs_tol=1e-9,
    ):
        return {}
    # WebProxy `good` is the policy; `goodTill` is an optional expiry date.
    fields: dict[str, Any] = {}
    if _nonnegative_price(price) and price > 0:
        fields[prefix + "Price"] = price
    if type(duration) is int and duration in {0, 1, 2}:
        fields[prefix + "GoodTill"] = duration
    return fields
