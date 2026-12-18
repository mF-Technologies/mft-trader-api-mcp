from __future__ import annotations

import math
from decimal import Decimal, InvalidOperation
from typing import Any

from .models import OrderIntent, PendingOrderState, Quote


def validate_pending_amount(rules: dict[str, Any], amount: float) -> None:
    if rules.get("enabled") is False or rules.get("tradable") is False:
        raise ValueError("Contract is not tradable for this account.")
    for key in ("contractSize", "minTradeLot", "minLotIncrementUnit"):
        value = rules.get(key)
        if (isinstance(value, bool) or not isinstance(value, (int, float))
                or not math.isfinite(value) or value <= 0):
            raise ValueError("Positive account contract size, minimum and increment are required.")
    size = Decimal(str(rules["contractSize"]))
    minimum = Decimal(str(rules["minTradeLot"])) * size
    increment = Decimal(str(rules["minLotIncrementUnit"])) * size
    if type(amount) not in {int, float} or not math.isfinite(amount) or amount <= 0:
        raise ValueError("amount must be finite and positive contract units.")
    units = Decimal(str(amount))
    try:
        aligned = units >= minimum and not (units - minimum) % increment
    except InvalidOperation:
        aligned = False
    if not aligned:
        raise ValueError("amount does not satisfy the account minimum/increment rules.")
    for key in ("maxLotPerTrade", "maxOrderLot", "tradeLimitLot"):
        value = rules.get(key)
        if value is None:
            continue
        if type(value) not in {int, float} or not math.isfinite(value) or value < 0:
            raise ValueError("Account maximum order lot is malformed.")
        if value and units > Decimal(str(value)) * size:
            raise ValueError("amount exceeds the account maximum order lot.")


def _alias(record: dict[str, Any], *names: str) -> Any:
    values = [record[name] for name in names if name in record]
    if not values:
        return None
    if any(type(value) is not type(values[0]) or value != values[0] for value in values):
        raise ValueError("Order fields contain conflicting aliases.")
    return values[0]


def order_reference(record: dict[str, Any]) -> str:
    values = [record[key] for key in ("ref", "orderNo", "orderRef") if key in record]
    if not values or any(
        isinstance(value, bool) or not isinstance(value, (str, int)) or not str(value).strip()
        for value in values
    ) or len({str(value).strip() for value in values}) != 1:
        raise ValueError("Order reference is missing or conflicting.")
    return str(values[0]).strip()


def order_client_id(record: dict[str, Any]) -> str | None:
    values = [record[key] for key in ("clientOrderId", "client_order_id") if key in record]
    if not values or all(value is None for value in values):
        return None
    if any(
        isinstance(value, bool) or not isinstance(value, (str, int))
        or not str(value).isdigit() or not 1 <= int(value) <= 2_147_483_647
        for value in values
    ) or len({str(value) for value in values}) != 1:
        raise ValueError("Order client ID is malformed or conflicting.")
    return str(values[0])


def _webproxy_limit_flag(record: dict[str, Any]) -> bool:
    value = record.get("limitOrStop")
    if type(value) is not bool:
        raise ValueError("The order type must be reported as a boolean.")
    # WebProxy reports true=stop; normalized terms and FxServer requests use true=limit.
    return not value


def read_order_state(record: dict[str, Any]) -> PendingOrderState:
    reference = order_reference(record)
    contract = _alias(record, "contract", "contractCode")
    side = _alias(record, "buyOrSell", "buySell")
    if not isinstance(contract, str) or not contract.strip() or type(side) is not bool:
        raise ValueError("Order contract and side must be reported reliably.")
    terms = {
        "price": _alias(record, "requestPrice", "price"), "amount": record.get("amount"),
        "limitOrStop": _webproxy_limit_flag(record), "goodTill": record.get("good"),
    }
    for prefix in ("takeProfit", "stopLoss"):
        terms[prefix + "Price"] = record.get(prefix + "Price")
        reported_good = record.get(prefix + "Good")
        terms[prefix + "GoodTill"] = None if reported_good == -1 else reported_good
    for key, value in terms.items():
        if key == "limitOrStop":
            if type(value) is not bool:
                raise ValueError("The order type must be reported as a boolean.")
        elif key.endswith("GoodTill") or key == "goodTill":
            if value is None and key != "goodTill":
                continue
            if type(value) is not int or value not in {0, 1, 2}:
                raise ValueError("The order good-till policy is missing or malformed.")
        elif value is None and key not in {"price", "amount"}:
            continue
        elif (isinstance(value, bool) or not isinstance(value, (int, float))
              or not math.isfinite(value)
              or (key in {"price", "amount"} and value <= 0)):
            raise ValueError("Order prices and amount must be finite numbers.")
    return PendingOrderState(
        order_ref=reference, contract=contract.strip().upper(), side="BUY" if side else "SELL",
        amount=terms["amount"], client_order_id=order_client_id(record), terms=terms,
        identity={key: record[key] for key in (
            "createDate", "tranDate", "close", "refOrder", "ocoRef", "liqList",
        ) if key in record},
    )


def same_order(before: PendingOrderState, after: PendingOrderState) -> bool:
    return before == after


def edited_order_fields(prior: PendingOrderState, changes: dict[str, Any], quote: Quote) -> None:
    if prior.identity.get("close") is True or prior.identity.get("liqList"):
        raise ValueError("Editing closing or linked protection orders is unsupported.")
    effective = dict(prior.terms, **changes)
    tp = effective.get("takeProfitPrice")
    sl = effective.get("stopLossPrice")
    # Preserve reported sentinels for read-back, without sending them as prices
    # or claiming that an omitted/unreported protective leg is definitely absent.
    tp = tp if tp is not None and tp > 0 else None
    sl = sl if sl is not None and sl > 0 else None
    pending_order_fields(
        prior.contract, effective["amount"], prior.side,
        "LIMIT" if effective["limitOrStop"] else "STOP", effective["price"],
        effective["goodTill"], quote,
        tp, effective.get("takeProfitGoodTill") if tp is not None else None,
        sl, effective.get("stopLossGoodTill") if sl is not None else None,
    )
    for prefix in ("takeProfit", "stopLoss"):
        value = effective.get(prefix + "Price")
        if prefix + "GoodTill" in changes and (value is None or value <= 0):
            raise ValueError("Protection expiry requires a reported or supplied positive price.")


def matches_edited_order(prior: PendingOrderState, current: PendingOrderState,
                         changes: dict[str, Any]) -> bool:
    terms = dict(prior.terms, **{key: value for key, value in changes.items() if key != "orderNo"})
    return (
        current.order_ref == prior.order_ref and current.contract == prior.contract
        and current.side == prior.side and current.identity == prior.identity
        and current.terms == terms
    )


def pending_order_fields(
    contract: str, amount: float, side: str, order_type: str, price: float,
    good_till: int, quote: Quote, take_profit_price: float | None,
    take_profit_good_till: int | None, stop_loss_price: float | None,
    stop_loss_good_till: int | None,
) -> dict[str, Any]:
    if side not in {"BUY", "SELL"} or order_type not in {"LIMIT", "STOP"}:
        raise ValueError("side must be BUY/SELL and order_type must be LIMIT/STOP.")
    for name, value in (("amount", amount), ("price", price),
                        ("take_profit_price", take_profit_price),
                        ("stop_loss_price", stop_loss_price)):
        if value is not None and (
            isinstance(value, bool) or not math.isfinite(value) or value <= 0
        ):
            raise ValueError(f"{name} must be a finite number greater than zero.")
    for value in (good_till, take_profit_good_till, stop_loss_good_till):
        if value is not None and (type(value) is not int or value not in {0, 1, 2}):
            raise ValueError("good_till fields must be 0 (Friday), 1 (Cancel), or 2 (Day End).")
    if good_till is None:
        raise ValueError("good_till is required.")
    market_price = quote.ask if side == "BUY" else quote.bid
    below = (side == "BUY") == (order_type == "LIMIT")
    if not (price < market_price if below else price > market_price):
        direction = "below" if below else "above"
        raise ValueError(f"The pending entry price must be {direction} the current side quote.")
    fields: dict[str, Any] = {
        "contractCode": contract, "amount": amount, "buyOrSell": side == "BUY",
        "price": price, "limitOrStop": order_type == "LIMIT", "goodTill": good_till,
        "close": False,
    }
    for prefix, protective_price, duration in (
        ("takeProfit", take_profit_price, take_profit_good_till),
        ("stopLoss", stop_loss_price, stop_loss_good_till),
    ):
        if protective_price is None:
            if duration is not None:
                raise ValueError(f"{prefix} good-till requires a corresponding price.")
            continue
        above = (side == "BUY") == (prefix == "takeProfit")
        if not (protective_price > price if above else protective_price < price):
            raise ValueError(f"{prefix} price must be on the protective side of the entry price.")
        fields[prefix + "Price"] = protective_price
        fields[prefix + "GoodTill"] = good_till if duration is None else duration
    return fields


def matches_pending_order(
    record: dict[str, Any], intent: OrderIntent, *, summary_only: bool = False,
) -> bool:
    """Match documented fields; correlation by client order ID is checked by the caller."""
    aliases = {
        "contractCode": "contract", "price": "requestPrice", "goodTill": "good",
        "takeProfitGoodTill": "takeProfitGood", "stopLossGoodTill": "stopLossGood",
    }
    for key, expected in intent.details.items():
        if summary_only and key not in {"contractCode", "amount", "buyOrSell", "price"}:
            continue
        # Snapshot schemas do not expose the close flag. ID plus the remaining full
        # order terms confirms submission; it does not establish a fill or position.
        if key == "close":
            if key in record and record[key] is not expected:
                return False
            continue
        name = aliases.get(key, key)
        try:
            # goodTill and *GoodTill are dates in WebProxy read models; good
            # and *Good contain the integer policies.
            names = (name, key) if (
                name != key and key != "goodTill" and not key.endswith("GoodTill")
            ) else (name,)
            actual = (
                _webproxy_limit_flag(record) if key == "limitOrStop" else _alias(record, *names)
            )
        except ValueError:
            return False
        if key == "buyOrSell":
            try:
                actual = _alias(record, "buyOrSell", "buySell")
            except ValueError:
                return False
        if key == "contractCode":
            if not isinstance(actual, str) or actual.strip().upper() != str(expected).upper():
                return False
        elif isinstance(expected, bool):
            if not isinstance(actual, bool) or actual is not expected:
                return False
        elif key in {"goodTill", "takeProfitGoodTill", "stopLossGoodTill"}:
            if type(actual) is not int or actual != expected:
                return False
        elif isinstance(expected, (int, float)):
            if (
                isinstance(actual, bool) or not isinstance(actual, (int, float))
                or not math.isfinite(actual)
                or not math.isclose(actual, expected, rel_tol=1e-9, abs_tol=1e-9)
            ):
                return False
        elif actual != expected:
            return False
    return True
