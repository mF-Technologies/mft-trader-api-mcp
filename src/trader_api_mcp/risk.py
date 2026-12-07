"""Summarize reported account values without estimating missing risk inputs."""

from __future__ import annotations

import math
import re
from decimal import Decimal
from typing import Any

from .models import (
    ContractExposure,
    ExposureSummary,
    ReportedMetric,
    StopLossContext,
    StopLossObservation,
)

MONETARY_FIELDS = (
    "balance", "equity", "freeMargin", "creditLimit", "dayPNL", "floatingPNL",
)
RATIO_FIELDS = ("marginRatio", "marginAlertRatio", "marginCallRatio", "marginCutRatio")
LIMITATIONS = [
    "Sources are separate reads, not an atomic snapshot; timestamps are local read times, "
    "not backend state timestamps. Server-side freshness is UNKNOWN.",
    "Amounts are contract units, not lots or monetary notional. Never sum amounts across "
    "contracts. Net amount does not remove gross exposure in hedged positions.",
    "Working-order amounts are separate requested quantities, not filled positions or "
    "guaranteed additional exposure; closing orders and conditional orders may differ.",
    "Monetary values are reported as supplied. The response does not establish each "
    "field's currency basis; settleCurrency and displayCurrency are context only.",
    "Margin ratios are decimals (2.2 means 220%), not percentages or permission to trade.",
    "Used margin, currency exposure, portfolio notional, concentration percentages, "
    "loss-at-stop and pre-trade affordability are UNKNOWN and are not calculated.",
    "UNKNOWN sections must not be interpreted as no positions, no orders, or low risk.",
]


def reported_number(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        number = float(value)
    except OverflowError:
        return None
    return number if math.isfinite(number) else None


def account_metrics(payload: Any) -> dict[str, ReportedMetric]:
    values = payload if isinstance(payload, dict) else {}
    result = {}
    for field in (*MONETARY_FIELDS, *RATIO_FIELDS):
        value = reported_number(values.get(field))
        result[field] = ReportedMetric(
            status="REPORTED" if value is not None else "UNKNOWN", value=value,
            unit="DECIMAL_RATIO" if field in RATIO_FIELDS else "API_MONETARY_VALUE",
        )
    return result


def reported_currencies(payload: Any) -> dict[str, str | None]:
    values = payload if isinstance(payload, dict) else {}
    result = {}
    for field in ("settleCurrency", "displayCurrency"):
        value = values.get(field)
        result[field] = (
            value if isinstance(value, str) and re.fullmatch(r"[A-Z0-9]{3,12}", value) else None
        )
    return result


def summarize_exposure(payload: Any, key: str) -> ExposureSummary:
    records = payload.get(key) if isinstance(payload, dict) else None
    if not isinstance(records, list):
        return ExposureSummary(status="UNKNOWN")
    groups: dict[str, tuple[int, Decimal, Decimal]] = {}
    references: set[int] = set()
    for record in records:
        if not isinstance(record, dict):
            return ExposureSummary(status="UNKNOWN")
        contract = record.get("contract")
        side = record.get("buySell")
        ref = record.get("ref")
        amount = reported_number(record.get("amount"))
        if (
            not isinstance(contract, str)
            or re.fullmatch(r"[A-Za-z0-9_.-]{1,64}", contract.strip()) is None
            or not isinstance(side, bool)
            or isinstance(ref, bool) or not isinstance(ref, int) or ref <= 0
            or ref in references or amount is None or amount <= 0
        ):
            return ExposureSummary(status="UNKNOWN")
        references.add(ref)
        # Preserve the API code's case; trim padding, without guessing symbol aliases.
        contract = contract.strip()
        count, buy, sell = groups.get(contract, (0, Decimal(0), Decimal(0)))
        quantity = Decimal(str(amount))
        groups[contract] = (count + 1, buy + quantity if side else buy,
                            sell if side else sell + quantity)
    exposures = []
    for contract, (count, buy, sell) in sorted(groups.items()):
        amounts = [float(value) for value in (buy, sell, buy + sell, buy - sell)]
        if not all(math.isfinite(value) for value in amounts):
            return ExposureSummary(status="UNKNOWN")
        exposures.append(ContractExposure(
            contract=contract, record_count=count, buy_amount=amounts[0],
            sell_amount=amounts[1], gross_amount=amounts[2], net_amount=amounts[3],
        ))
    return ExposureSummary(status="COMPLETE", record_count=len(records), by_contract=exposures)


def stop_loss_context(payload: Any, exposure: ExposureSummary) -> StopLossContext:
    if exposure.status != "COMPLETE":
        return StopLossContext()
    records = payload["positions"]
    observations: list[StopLossObservation] = []
    reported = 0
    for record in records:
        price = reported_number(record.get("stopLossPrice"))
        price = price if price is not None and price > 0 else None
        reported += price is not None
        if len(observations) < 100:
            observations.append(StopLossObservation(
                position_ref=record["ref"], contract=record["contract"].strip(),
                amount=record["amount"], stop_loss=price,
                status="REPORTED_LEVEL" if price is not None else "UNREPORTED",
            ))
    unreported = len(records) - reported
    return StopLossContext(
        status="PARTIAL" if unreported else "COMPLETE", reported_level_count=reported,
        unreported_count=unreported, positions=observations,
        omitted_count=max(0, len(records) - len(observations)),
    )
