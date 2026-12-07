"""Read-only linear Forex scenarios in the contract's reported counter currency."""

from __future__ import annotations

import math
import re
from decimal import ROUND_FLOOR, Decimal, localcontext
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from .models import AccountBinding, Quote, RiskSourceRead, RiskSummary
from .risk import reported_number

Positive = Annotated[float, Field(strict=True, gt=0, allow_inf_nan=False)]


class TradeRiskRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    contract: str = Field(min_length=1, max_length=64, pattern=r"^[A-Za-z0-9_.-]+$")
    side: Literal["BUY", "SELL"]
    stop_loss: Positive
    amount: Positive | None = None
    risk_budget: Positive | None = None
    budget_currency: str | None = Field(default=None, pattern=r"^[A-Z]{3}$")

    @model_validator(mode="after")
    def validate_request(self) -> TradeRiskRequest:
        if self.amount is None and self.risk_budget is None:
            raise ValueError("Supply amount, risk_budget, or both.")
        if (self.risk_budget is None) != (self.budget_currency is None):
            raise ValueError("risk_budget and budget_currency must be supplied together.")
        self.contract = self.contract.upper()
        return self


class RiskCalculation(BaseModel):
    status: Literal["AVAILABLE", "UNAVAILABLE"] = "UNAVAILABLE"
    value: float | None = None
    unit: Literal["MONETARY", "CONTRACT_UNITS"]
    currency: str | None = None
    reason: str = "Required authoritative inputs are unavailable."


class TradeRiskEstimate(BaseModel):
    request: TradeRiskRequest
    account_binding: AccountBinding
    sources: dict[str, RiskSourceRead] = Field(default_factory=dict)
    quote: Quote | None = None
    entry_price: float | None = None
    price_basis: Literal["ASK", "BID"]
    contract_basis: dict[str, Any] = Field(default_factory=dict)
    formula: Literal["LINEAR_FOREX_COUNTER_CURRENCY"] = "LINEAR_FOREX_COUNTER_CURRENCY"
    loss_at_stop: RiskCalculation = Field(
        default_factory=lambda: RiskCalculation(unit="MONETARY"),
    )
    budget_amount: RiskCalculation = Field(
        default_factory=lambda: RiskCalculation(unit="CONTRACT_UNITS"),
    )
    budget_loss_at_stop: RiskCalculation = Field(
        default_factory=lambda: RiskCalculation(unit="MONETARY"),
    )
    quantity_caps: dict[str, float] = Field(default_factory=dict)
    limitations: list[str] = Field(
        default_factory=lambda: [
            "Linear Forex price loss only: units times adverse entry-to-stop distance. "
            "BUY uses the observed ask; SELL uses bid. These are not locked execution prices.",
            "Results use the reported counter currency. No conversion, equity percentage, "
            "margin affordability or backend settlement P/L is inferred.",
            "Fees, financing, gaps and slippage are excluded. A stop may fill beyond its level; "
            "this is not a maximum-loss guarantee or an instruction to trade.",
            "Sizing counts gross open and working-order units against the net-position cap "
            "conservatively, with no hedging offsets. Reads are non-atomic and limits can change.",
        ]
    )


def _decimal(value: Any) -> Decimal | None:
    number = reported_number(value)
    return Decimal(str(number)) if number is not None and number > 0 else None


def _available(
    value: Decimal, unit: Literal["MONETARY", "CONTRACT_UNITS"], currency: str | None = None
) -> RiskCalculation:
    converted = float(value)
    if (
        not math.isfinite(converted)
        or converted <= 0
        or (unit == "CONTRACT_UNITS" and Decimal(str(converted)) != value)
    ):
        return RiskCalculation(
            unit=unit, currency=currency, reason="Result is outside numeric range."
        )
    return RiskCalculation(
        status="AVAILABLE",
        value=converted,
        unit=unit,
        currency=currency,
        reason="Estimate from the reported inputs; see limitations.",
    )


def calculate_trade_risk(
    result: TradeRiskEstimate,
    settings: list[dict[str, Any]] | None,
    portfolio: RiskSummary | None,
    *,
    now_ms: int,
) -> TradeRiskEstimate:
    """Populate independent loss and sizing results without account mutations."""
    request = result.request
    matches = [
        item
        for item in settings or []
        if isinstance(item, dict) and item.get("market") == request.contract
    ]
    reason = None
    if len(matches) != 1:
        reason = "A unique exact contract settings record is required."
    else:
        contract = matches[0]
        base, counter = contract.get("baseCurr"), contract.get("counterCurr")
        if type(contract.get("category")) is not int or contract["category"] != 0:
            reason = "Only category=0 linear Forex scenarios are supported."
        elif (
            not isinstance(base, str)
            or not isinstance(counter, str)
            or re.fullmatch(r"[A-Z]{3}", base) is None
            or re.fullmatch(r"[A-Z]{3}", counter) is None
            or base == counter
        ):
            reason = "Distinct authoritative base and counter currencies are required."
        elif contract.get("enabled") is not True or contract.get("tradable") is not True:
            reason = "The contract must be explicitly enabled and tradable for this account."
        else:
            result.contract_basis = {
                key: contract[key]
                for key in (
                    "market",
                    "category",
                    "baseCurr",
                    "counterCurr",
                )
            }
            result.contract_basis.update(
                {
                    key: reported_number(contract.get(key))
                    for key in (
                        "contractSize",
                        "minTradeLot",
                        "minLotIncrementUnit",
                        "maxLotPerTrade",
                        "maxOrderLot",
                        "tradeLimitLot",
                        "maxNetOpenPositionLot",
                    )
                }
            )
    price = result.quote
    if reason is None and (
        price is None
        or price.contract != request.contract
        or price.freshness.status != "FRESH"
        or _decimal(price.bid) is None
        or _decimal(price.ask) is None
        or price.bid > price.ask
    ):
        reason = "A fresh, valid quote for the exact contract is required."
    if price is not None and (_decimal(price.bid) is None or _decimal(price.ask) is None):
        result.quote = None
    if reason is None and price is not None:
        timing = price.freshness
        stamp, limit = timing.timestamp_ms, _decimal(timing.max_age_seconds)
        if (
            timing.timestamp_basis != "LOCAL_RECEIVE_TIME"
            or stamp is None
            or limit is None
            or stamp <= 0
            or now_ms < stamp
            or Decimal(now_ms - stamp) / 1000 > limit
        ):
            reason = "Quote freshness could not be verified after the other reads."
    if reason is not None:
        for calculation in (result.loss_at_stop, result.budget_amount, result.budget_loss_at_stop):
            calculation.reason = reason
        return result
    # The gates above establish the exact settings and positive quote values.
    contract = matches[0]
    assert price is not None
    result.entry_price = price.ask if request.side == "BUY" else price.bid
    with localcontext() as context:
        context.prec = 1000
        entry = Decimal(str(result.entry_price))
        stop = Decimal(str(request.stop_loss))
        distance = entry - stop if request.side == "BUY" else stop - entry
        if (
            distance <= 0
            or (request.side == "BUY" and stop >= Decimal(str(price.bid)))
            or (request.side == "SELL" and stop <= Decimal(str(price.ask)))
        ):
            for calculation in (
                result.loss_at_stop,
                result.budget_amount,
                result.budget_loss_at_stop,
            ):
                calculation.reason = "Stop must be below bid for BUY or above ask for SELL."
            return result
        currency = contract["counterCurr"]
        size = _decimal(contract.get("contractSize"))
        minimum = _decimal(contract.get("minTradeLot"))
        increment = _decimal(contract.get("minLotIncrementUnit"))
        if size is None or minimum is None or increment is None:
            for calculation in (
                result.loss_at_stop,
                result.budget_amount,
                result.budget_loss_at_stop,
            ):
                calculation.reason = (
                    "Positive contractSize, minTradeLot and increment are required."
                )
            return result
        minimum *= size
        increment *= size
        if request.amount is not None:
            amount = Decimal(str(request.amount))
            caps = [
                _decimal(contract.get(key))
                for key in (
                    "maxLotPerTrade",
                    "maxOrderLot",
                    "tradeLimitLot",
                )
            ]
            if (
                amount < minimum
                or (amount - minimum) % increment != 0
                or any(cap is not None and amount > cap * size for cap in caps)
            ):
                result.loss_at_stop.reason = (
                    "Amount violates the reported lot rules or quantity cap."
                )
            else:
                result.loss_at_stop = _available(amount * distance, "MONETARY", currency)
        else:
            result.loss_at_stop.reason = "No amount was requested."
        _size_for_budget(result, portfolio, contract, size, minimum, increment, distance, currency)
    return result


def _size_for_budget(
    result: TradeRiskEstimate,
    portfolio: RiskSummary | None,
    contract: dict[str, Any],
    size: Decimal,
    minimum: Decimal,
    increment: Decimal,
    distance: Decimal,
    currency: str,
) -> None:
    request = result.request
    reason = None
    if request.risk_budget is None:
        reason = "No risk budget was requested."
    elif request.budget_currency != currency:
        reason = "Currency conversion is unavailable; supply a budget in the counter currency."
    elif (
        portfolio is None
        or portfolio.account_binding != result.account_binding
        or portfolio.open_positions.status != "COMPLETE"
        or portfolio.working_orders.status != "COMPLETE"
    ):
        reason = "Complete account-bound position and working-order quantities are required."
    caps = {
        key: _decimal(contract.get(key))
        for key in (
            "maxLotPerTrade",
            "maxOrderLot",
            "tradeLimitLot",
            "maxNetOpenPositionLot",
        )
    }
    if reason is None and any(value is None for value in caps.values()):
        reason = (
            "Positive reported account quantity caps are required; absent/zero is not unlimited."
        )
    if reason is not None:
        result.budget_amount.reason = result.budget_loss_at_stop.reason = reason
        return
    assert portfolio is not None and request.risk_budget is not None
    quantities = [
        item.gross_amount
        for group in (portfolio.open_positions, portfolio.working_orders)
        for item in group.by_contract
        if item.contract == request.contract
    ]
    # Refuse malformed externally constructed summaries rather than creating headroom.
    if any(reported_number(value) is None or value < 0 for value in quantities):
        result.budget_amount.reason = result.budget_loss_at_stop.reason = (
            "Invalid account quantities."
        )
        return
    used = sum((Decimal(str(value)) for value in quantities), Decimal(0))
    limits = {key: value * size for key, value in caps.items() if value is not None}
    limits["gross_remaining_headroom"] = max(Decimal(0), limits["maxNetOpenPositionLot"] - used)
    if any(not math.isfinite(float(value)) for value in limits.values()):
        result.budget_amount.reason = result.budget_loss_at_stop.reason = (
            "Account quantity caps exceed numeric range."
        )
        return
    result.quantity_caps = {key: float(value) for key, value in limits.items()}
    budget = Decimal(str(request.risk_budget))
    ceiling = min(budget / distance, *limits.values())
    if ceiling < minimum:
        result.budget_amount.reason = result.budget_loss_at_stop.reason = (
            "Budget or conservative account headroom is below the minimum valid amount."
        )
        return
    steps = ((ceiling - minimum) / increment).to_integral_value(rounding=ROUND_FLOOR)
    amount = minimum + steps * increment
    result.budget_amount = _available(amount, "CONTRACT_UNITS")
    result.budget_loss_at_stop = _available(amount * distance, "MONETARY", currency)
    if (
        result.budget_amount.status != "AVAILABLE"
        or result.budget_loss_at_stop.status != "AVAILABLE"
    ):
        result.budget_amount = RiskCalculation(
            unit="CONTRACT_UNITS", reason="Result exceeds numeric range."
        )
        result.budget_loss_at_stop = RiskCalculation(
            unit="MONETARY", reason="Result exceeds numeric range."
        )
