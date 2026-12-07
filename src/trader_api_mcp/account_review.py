"""Bounded, credential-free projections of current state and dated activity."""

from __future__ import annotations

import json
import re
from datetime import date, datetime
from typing import Any, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

from .models import AccountBinding, ReportedMetric, RiskSourceRead
from .risk import account_metrics, reported_currencies, reported_number

MAX_SCAN = 1000


class ActivityRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    begin_date: str = Field(max_length=10, description="Report begin date, YYYY-MM-DD.")
    end_date: str = Field(
        max_length=10, description="Report end date, YYYY-MM-DD; at most 31 inclusive days.",
    )
    currency: Literal["settle", "display"] = "settle"
    limit: int = Field(default=50, ge=1, le=100, strict=True)

    @model_validator(mode="after")
    def validate_dates(self) -> Self:
        try:
            begin, end = (date.fromisoformat(value) for value in (self.begin_date, self.end_date))
        except ValueError:
            raise ValueError("Dates must be valid YYYY-MM-DD report dates.") from None
        if begin.isoformat() != self.begin_date or end.isoformat() != self.end_date:
            raise ValueError("Dates must use YYYY-MM-DD.")
        if not 0 <= (end - begin).days < 31:
            raise ValueError("Request 1 to 31 inclusive report days in chronological order.")
        return self


class ReviewCollection(BaseModel):
    status: Literal["COMPLETE", "PARTIAL", "UNAVAILABLE"] = "UNAVAILABLE"
    records: list[dict[str, Any]] = Field(default_factory=list)
    received_count: int | None = None
    invalid_count: int = 0
    duplicate_count: int = 0
    omitted_count: int = 0
    reason: str = "Collection unavailable or malformed; not evidence of an empty account."


class AccountReview(BaseModel):
    account_binding: AccountBinding
    sources: dict[str, RiskSourceRead]
    atomic_snapshot: Literal[False] = False
    account_metrics: dict[str, ReportedMetric]
    reported_currencies: dict[str, str | None]
    positions: ReviewCollection
    orders: dict[str, ReviewCollection]
    limitations: list[str]


class UnavailableTotal(BaseModel):
    status: Literal["UNAVAILABLE"] = "UNAVAILABLE"
    value: None = None
    currency: Literal["UNKNOWN"] = "UNKNOWN"
    reason: str


class ActivityReview(BaseModel):
    account_binding: AccountBinding
    request: ActivityRequest
    sources: dict[str, RiskSourceRead]
    atomic_snapshot: Literal[False] = False
    executed_orders: ReviewCollection
    liquidations: ReviewCollection
    range_completeness: Literal["UNKNOWN"] = "UNKNOWN"
    pagination: Literal["NOT_SUPPORTED_BY_PUBLISHED_CONTRACT"] = (
        "NOT_SUPPORTED_BY_PUBLISHED_CONTRACT"
    )
    totals: dict[str, UnavailableTotal]
    limitations: list[str]


CURRENT_LIMITATIONS = [
    "Fresh GET reads, not a cache or an atomic snapshot. Times are local read times, not "
    "backend state timestamps. Manual changes appear only as reported by these new reads.",
    "COMPLETE describes a validated, untruncated returned collection, not guaranteed backend "
    "freshness. PARTIAL/UNAVAILABLE must not be described as no positions or orders.",
    "Records project published fields only. Amounts are contract units, not lots; monetary "
    "field currencies remain UNKNOWN. Missing protection fields do not prove no SL/TP.",
    "Events are refresh hints, not execution proof; use the original execution intent for "
    "reconciliation. This review does not subscribe to quotes or change the account.",
]
ACTIVITY_LIMITATIONS = [
    "Report dates are sent unchanged; the API does not define timezone or boundary inclusion. "
    "The 31-day range and record limit are adapter bounds, not server pagination parameters.",
    "No documented page/count/cursor or total exists. COMPLETE describes the returned array "
    "only; even an empty array does not establish complete coverage of the requested range.",
    "Each source uses an independent read, without adapter polling or invented pagination; "
    "existing transport authentication refresh may retry. Output is "
    "bounded and preserves API order, not guaranteed newest-first. At most 1000 rows per "
    "source are inspected; omitted rows and malformed/conflicting records prevent completeness.",
    "Exact projected duplicates are removed within each source. Never combine executed-order "
    "commission and liquidation commission: their overlap/netting is not defined.",
    "PL, commission and floatInterest remain reported record values. storage is per lot, not "
    "a total fee. currency selects the API conversion basis, not a verified currency code. "
    "No range P&L, fee, net-return or performance totals can be established from these reads.",
]

# Only bounded published scalar fields cross the model boundary; no remarks, account IDs,
# arbitrary nested content or authentication fields from the upstream response are copied.
_CURRENT = {
    "ref": "ref", "contract": "code", "buySell": "bool", "amount": "positive",
    "price": "number", "requestPrice": "number", "accPL": "number", "tranDate": "date",
}
_EXECUTED = {
    "ref": "ref", "type": "type", "tranDate": "date", "contractCode": "code",
    "commission": "number", "buySellType": "bool", "buyAmount": "number",
    "sellAmount": "number", "rate": "number", "newLiq": "newLiq", "executionTime": "date",
}
_LIQUIDATIONS = {
    "origRef": "ref", "liqRef": "ref", "origTranDate": "date", "liqTranDate": "date",
    "contractCode": "code", "amount": "positive", "liqBuySellType": "bool",
    "openRate": "number", "closeRate": "number", "PL": "number", "storage": "number",
    "commission": "number", "floatInterest": "number", "tpRate": "number", "slRate": "number",
    "liqTranDateTime": "date", "origTranDateTime": "date",
}


def _valid(value: Any, kind: str) -> bool:
    if kind in {"number", "positive"}:
        number = reported_number(value)
        return number is not None and (kind == "number" or number > 0)
    if kind == "ref":
        return (isinstance(value, int) and not isinstance(value, bool) and 0 < value < 10**20) or (
            isinstance(value, str) and re.fullmatch(r"[1-9][0-9]{0,19}", value) is not None
        )
    if kind == "bool":
        return isinstance(value, bool)
    if not isinstance(value, str):
        return False
    if kind == "code":
        return re.fullmatch(r"[A-Za-z0-9_.-]{1,64}", value) is not None
    if kind == "type":
        return value in {"market", "stop", "limit"}
    if kind == "newLiq":
        return value in {"New", "Liq"}
    if kind == "date":
        # Keep the reported timestamp and offset rather than guessing a trading timezone.
        if not re.fullmatch(r"[0-9TZtz:+. -]{10,40}", value):
            return False
        try:
            date.fromisoformat(value[:10])
            if len(value) > 10:
                datetime.fromisoformat(value)
        except ValueError:
            return False
        return True
    return False


def review_collection(payload: Any, kind: str, limit: int) -> ReviewCollection:
    if not isinstance(payload, list):
        return ReviewCollection()
    current = kind in {"positions", "orders"}
    fields = _CURRENT if current else (
        _EXECUTED if kind == "executed" else _LIQUIDATIONS
    )
    required = {
        "positions": ("ref", "contract", "buySell", "amount"),
        "orders": ("ref", "contract", "buySell", "amount"),
        "executed": ("ref", "type", "newLiq", "tranDate", "contractCode"),
        "liquidations": (
            "origRef", "liqRef", "origTranDate", "liqTranDate", "contractCode", "amount",
        ),
    }[kind]
    required_reported = {
        "positions": ("price", "accPL"), "orders": ("requestPrice",),
        "executed": tuple(_EXECUTED), "liquidations": tuple(_LIQUIDATIONS),
    }[kind]
    nullable = {"tpRate", "slRate"} if kind == "liquidations" else set()
    records: list[dict[str, Any]] = []
    seen: set[str] = set()
    identities: dict[tuple[str, ...], str] = {}
    invalid = duplicates = omitted = 0
    for raw in payload[:MAX_SCAN]:
        if not isinstance(raw, dict) or any(
            key not in raw or not _valid(raw[key], fields[key]) for key in required
        ):
            invalid += 1
            continue
        projected = {key: (float(raw[key]) if rule in {"number", "positive"} else raw[key])
                     for key, rule in fields.items()
                     if key in raw and _valid(raw[key], rule)}
        row_invalid = any(
            key not in projected and not (key in nullable and key in raw and raw[key] is None)
            for key in required_reported
        ) or any(
            key in raw and key not in projected and raw[key] is not None for key in fields
        )
        encoded = json.dumps(projected, sort_keys=True, allow_nan=False)
        if encoded in seen:
            invalid += row_invalid
            duplicates += 1
            continue
        seen.add(encoded)
        identity_fields = required[:-1] if kind == "liquidations" else (
            ("ref",) if current else required
        )
        identity = tuple(str(raw[key]) for key in identity_fields)
        if identity in identities and identities[identity] != encoded:
            row_invalid = True
        invalid += row_invalid
        identities[identity] = encoded
        if len(records) < limit:
            records.append(projected)
        else:
            omitted += 1
    omitted += max(0, len(payload) - MAX_SCAN)
    partial = bool(invalid or omitted or (duplicates and current))
    return ReviewCollection(
        status="PARTIAL" if partial else "COMPLETE", records=records,
        received_count=len(payload), invalid_count=invalid, duplicate_count=duplicates,
        omitted_count=omitted,
        reason=(
            "Returned data is invalid, conflicting, duplicated or omitted; do not infer absence."
            if partial else "Validated returned collection only; see source and coverage limits."
        ),
    )


def build_account_review(
    binding: AccountBinding, sources: dict[str, RiskSourceRead], balance: Any,
    positions: Any, orders: Any, limit: int,
) -> AccountReview:
    return AccountReview(
        account_binding=binding, sources=sources, account_metrics=account_metrics(balance),
        reported_currencies=reported_currencies(balance),
        positions=review_collection(
            positions.get("positions") if isinstance(positions, dict) else None, "positions", limit,
        ), orders={key: review_collection(
            orders.get(key) if isinstance(orders, dict) else None, "orders", limit,
        ) for key in ("workingOrders", "executedOrders", "cancelledOrders")},
        limitations=CURRENT_LIMITATIONS,
    )


def build_activity_review(
    binding: AccountBinding, request: ActivityRequest, sources: dict[str, RiskSourceRead],
    orders: Any, deals: Any,
) -> ActivityReview:
    return ActivityReview(
        account_binding=binding, request=request, sources=sources,
        executed_orders=review_collection(orders, "executed", request.limit),
        liquidations=review_collection(deals, "liquidations", request.limit),
        totals={key: UnavailableTotal(reason=reason) for key, reason in {
            "realized_pl": "Requested-range coverage and monetary currency are unverified.",
            "fees": "Coverage, fee overlap and storage per-lot conversion are unverified.",
            "net_pl": "Netting definitions, currency and complete coverage are unverified.",
        }.items()}, limitations=ACTIVITY_LIMITATIONS,
    )
