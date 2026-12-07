from __future__ import annotations

import math
import time
from collections.abc import Awaitable, Callable
from typing import Any, Literal, TypeGuard

from trader_api_examples.api import _record_client_order_id, _record_ref

from .market_orders import linked_protection_fields
from .models import OrderIntent, PositionProtectionState

PREFIXES = ("takeProfit", "stopLoss")


def _positive_number(value: Any) -> TypeGuard[int | float]:
    if type(value) not in {int, float}:
        return False
    try:
        return math.isfinite(value) and value > 0
    except OverflowError:
        return False


def protection_reference(value: Any) -> str | None:
    if type(value) not in {str, int}:
        return None
    reference = str(value)
    try:
        return reference if reference.isdecimal() and int(reference) > 0 else None
    except ValueError:
        return None


def position_identity(detail: dict[str, Any], reference: str) -> dict[str, Any]:
    contract = detail.get("contractCode")
    amount = detail.get("amount")
    side = detail.get("buyOrSell")
    if (
        _record_ref(detail) != reference or not isinstance(contract, str) or not contract.strip()
        or type(side) is not bool or not _positive_number(amount)
    ):
        raise ValueError("Position identity or full remaining amount cannot be verified.")
    return {
        "position_ref": reference, "contract": contract.strip().upper(),
        "side": "BUY" if side else "SELL", "amount": amount,
        "entry_client_order_id": _record_client_order_id(detail),
    }


def _flat_terms(detail: dict[str, Any]) -> dict[str, Any]:
    terms: dict[str, Any] = {}
    for prefix in PREFIXES:
        price = detail.get(prefix + "Price")
        policy = detail.get(prefix + "GoodTill")
        positive = _positive_number(price)
        terms[prefix + "Price"] = price if positive else None
        terms[prefix + "GoodTill"] = (
            policy if positive and type(policy) is int and policy in {0, 1, 2} else None
        )
    # Missing/sentinel prices are unreported, not proof that a level is absent.
    return terms


async def read_protection_state(
    reference: str,
    read_position: Callable[[str], Awaitable[dict[str, Any] | None]],
    read_order: Callable[[str, int], Awaitable[dict[str, Any] | None]],
) -> tuple[PositionProtectionState, dict[str, dict[str, Any]]]:
    detail = await read_position(reference)
    if not isinstance(detail, dict):
        raise ValueError("Position is closed or its detail is unavailable.")
    identity = position_identity(detail, reference)
    linked = any(prefix + "Order" in detail for prefix in PREFIXES)
    order_refs: dict[str, str | None] = {}
    terms = _flat_terms(detail)
    orders: dict[str, dict[str, Any]] = {}
    identity_intent = OrderIntent(
        intent_id="read-only", confirmation_token="", operation="position_protection",
        contract=identity["contract"], side=identity["side"], amount=identity["amount"],
        order_ref=reference, expires_at=0,
    )
    if linked:
        terms = dict.fromkeys(terms)
        for prefix in PREFIXES:
            attached = detail.get(prefix + "Order")
            order_ref = protection_reference(_record_ref(attached)) if isinstance(
                attached, dict,
            ) else None
            if attached is not None and order_ref is None:
                raise ValueError("An attached protection order has no reliable reference.")
            order_refs[prefix] = order_ref
            if order_ref is None:
                continue
            order = await read_order(order_ref, 1)
            observed = linked_protection_fields(
                order, identity_intent, prefix=prefix, order_ref=order_ref, position_ref=reference,
            )
            # WebProxy uses true=stop; FxServer position attachments use true=limit.
            if (
                not isinstance(order, dict) or len(observed) != 2
                or type(order.get("limitOrStop")) is not bool
                or order["limitOrStop"] is not (prefix == "stopLoss")
            ):
                raise ValueError("Linked protection terms or position association are unavailable.")
            orders[prefix] = order
            terms.update(observed)
        refs = [value for value in order_refs.values() if value is not None]
        if len(set(refs)) != len(refs):
            raise ValueError("SL and TP cannot share one protection order reference.")
        for prefix, order in orders.items():
            repeated = await read_order(order_refs[prefix] or "", 1)
            fields = (
                "ref", "contract", "buyOrSell", "amount", "liqList", "limitOrStop",
                "requestPrice", "good", "clientOrderId", "client_order_id",
            )
            repeated_terms = linked_protection_fields(
                repeated, identity_intent, prefix=prefix, order_ref=order_refs[prefix] or "",
                position_ref=reference,
            )
            if (
                not isinstance(repeated, dict) or len(repeated_terms) != 2
                or type(repeated.get("limitOrStop")) is not bool
                or any(order.get(key) != repeated.get(key) for key in fields)
            ):
                raise ValueError("Linked protection changed during read-back; read it again.")
    else:
        order_refs = dict.fromkeys(PREFIXES)
    # Recheck identity, links and flat fields after potentially slow order reads.
    current = await read_position(reference)
    keys = tuple(prefix + suffix for prefix in PREFIXES for suffix in (
        "Price", "GoodTill", "Order",
    ))
    if (
        not isinstance(current, dict) or position_identity(current, reference) != identity
        or any((key in current) != (key in detail) or current.get(key) != detail.get(key)
               for key in keys)
    ):
        raise ValueError("Position changed during protection read-back; read it again.")
    source: Literal["POSITION_DETAIL", "LINKED_WORKING_ORDER_DETAIL"] = (
        "LINKED_WORKING_ORDER_DETAIL" if linked else "POSITION_DETAIL"
    )
    return PositionProtectionState(
        **identity, terms=terms, order_refs=order_refs, source=source,
        checked_at_ms=int(time.time() * 1000),
    ), orders


def same_protection_state(left: PositionProtectionState, right: PositionProtectionState) -> bool:
    return left.model_dump(exclude={"checked_at_ms"}) == right.model_dump(exclude={"checked_at_ms"})


def same_position(left: PositionProtectionState, right: PositionProtectionState) -> bool:
    fields = {"position_ref", "contract", "side", "amount", "entry_client_order_id"}
    return left.model_dump(include=fields) == right.model_dump(include=fields)


def correlated_protection(
    state: PositionProtectionState, orders: dict[str, dict[str, Any]],
    response_refs: dict[str, str], client_order_id: int,
) -> bool:
    if set(orders) != set(PREFIXES):
        return False
    for prefix in PREFIXES:
        reported_id = _record_client_order_id(orders[prefix])
        if prefix in response_refs and response_refs[prefix] != state.order_refs[prefix]:
            return False
        if reported_id not in {None, str(client_order_id)}:
            return False
        if reported_id != str(client_order_id) and (
            state.order_refs[prefix] is None
            or response_refs.get(prefix) != state.order_refs[prefix]
        ):
            return False
    return True
