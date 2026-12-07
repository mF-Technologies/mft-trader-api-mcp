from __future__ import annotations

from enum import StrEnum
from typing import Any, Literal, Self

from pydantic import BaseModel, Field, model_validator


class ExecutionState(StrEnum):
    PREPARED = "PREPARED"
    EXECUTED = "EXECUTED"
    REJECTED = "REJECTED"
    UNKNOWN = "UNKNOWN"


class Freshness(BaseModel):
    status: Literal["FRESH", "STALE", "UNKNOWN", "UNAVAILABLE"] = "UNKNOWN"
    checked_at_ms: int | None = None
    timestamp_ms: int | None = None
    age_seconds: float | None = None
    max_age_seconds: float | None = None
    timestamp_basis: Literal["LOCAL_RECEIVE_TIME", "BAR_END_TIME", "UNKNOWN"] = "UNKNOWN"
    reason: str = "No timing evidence is available."


class Quote(BaseModel):
    contract: str
    bid: float
    ask: float
    price_tag_present: bool
    source: str = "PRICE_AGENT"
    freshness: Freshness = Field(default_factory=Freshness)


class HistoricalBars(BaseModel):
    contract: str
    period_type: int
    requested_count: int
    bars: list[dict[str, Any]]
    source: str = "CHART_SERVER"
    freshness: Freshness
    irregular_intervals: int = 0


class MarketStatus(BaseModel):
    contract: str
    checked_at_ms: int
    market_state: Literal["UNKNOWN"] = "UNKNOWN"
    market_state_reason: str = (
        "The weekly schedule has no timezone or holiday calendar; "
        "data availability does not prove that the market is open or closed."
    )
    trading_hours: list[dict[str, Any]] | None
    quote: Freshness
    bars: Freshness
    errors: dict[str, str] = Field(default_factory=dict)


class AccountSnapshot(BaseModel):
    balance: dict[str, Any]
    positions: list[dict[str, Any]]
    orders: dict[str, list[dict[str, Any]]]


class AccountBinding(BaseModel):
    environment: Literal["demo", "live", "unverified"]
    fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")
    basis: Literal["LOCAL_CREDENTIAL_CONTEXT"] = "LOCAL_CREDENTIAL_CONTEXT"


class ReportedMetric(BaseModel):
    status: Literal["REPORTED", "UNKNOWN"]
    value: float | None = None
    unit: Literal["API_MONETARY_VALUE", "DECIMAL_RATIO"]
    currency: Literal["UNKNOWN"] = "UNKNOWN"


class ContractExposure(BaseModel):
    contract: str
    record_count: int
    buy_amount: float
    sell_amount: float
    gross_amount: float
    net_amount: float
    unit: Literal["CONTRACT_UNITS"] = "CONTRACT_UNITS"


class ExposureSummary(BaseModel):
    status: Literal["COMPLETE", "UNKNOWN"]
    record_count: int | None = None
    by_contract: list[ContractExposure] = Field(default_factory=list)


class RiskSourceRead(BaseModel):
    endpoint: str
    started_at_ms: int
    completed_at_ms: int
    status: Literal["AVAILABLE", "UNAVAILABLE"]
    error: str | None = None


class StopLossObservation(BaseModel):
    position_ref: int
    contract: str
    amount: float
    status: Literal["REPORTED_LEVEL", "UNREPORTED"]
    stop_loss: float | None = None


class StopLossContext(BaseModel):
    status: Literal["COMPLETE", "PARTIAL", "UNKNOWN"] = "UNKNOWN"
    reported_level_count: int | None = None
    unreported_count: int | None = None
    omitted_count: int = 0
    positions: list[StopLossObservation] = Field(default_factory=list)
    reason: str = (
        "A missing/sentinel SL field is unreported, not proof of no protection. "
        "Read position detail and linked working orders before concluding a stop is absent. "
        "A reported price alone does not verify an active broker stop."
    )


class RiskSummary(BaseModel):
    account_binding: AccountBinding
    sources: dict[str, RiskSourceRead]
    atomic_snapshot: Literal[False] = False
    account_metrics: dict[str, ReportedMetric]
    reported_currencies: dict[str, str | None]
    open_positions: ExposureSummary
    working_orders: ExposureSummary
    stop_loss_context: StopLossContext = Field(default_factory=StopLossContext)
    limitations: list[str]


class PositionProtectionState(BaseModel):
    position_ref: str
    contract: str
    side: Literal["BUY", "SELL"]
    amount: float
    entry_client_order_id: str | None = None
    terms: dict[str, float | int | None]
    order_refs: dict[str, str | None]
    source: Literal["POSITION_DETAIL", "LINKED_WORKING_ORDER_DETAIL"]
    checked_at_ms: int


class PositionReduction(BaseModel):
    position_ref: str
    contract: str
    side: Literal["BUY", "SELL"]
    prior_amount: float
    requested_close_amount: float
    expected_remaining_amount: float
    entry_client_order_id: str | None = None
    unit: Literal["CONTRACT_UNITS"] = "CONTRACT_UNITS"


class PendingOrderState(BaseModel):
    order_ref: str
    contract: str
    side: Literal["BUY", "SELL"]
    amount: float
    client_order_id: str | None = None
    terms: dict[str, Any]
    identity: dict[str, Any] = Field(default_factory=dict)


class OrderIntent(BaseModel):
    intent_id: str
    confirmation_token: str
    operation: str
    contract: str
    amount: float
    side: str | None = None
    order_ref: str | None = None
    quote: Quote | None = None
    execution_price_source: str = "SERVER_LATEST_PRICE"
    expires_at: float
    confirmation_required: bool = True
    details: dict[str, Any] = Field(default_factory=dict)
    prior_position: PositionProtectionState | None = None
    position_reduction: PositionReduction | None = None
    prior_order: PendingOrderState | None = None
    account_binding: AccountBinding | None = None
    request_hash: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")


class ProtectionEvidence(BaseModel):
    status: Literal["UNKNOWN", "VERIFIED", "MISMATCH"] = "UNKNOWN"
    requested: dict[str, Any]
    observed: dict[str, Any] = Field(default_factory=dict)
    checked_at_ms: int | None = None
    reason: str = "Requested protection has not been verified from position detail."


class ExecutionOutcome(BaseModel):
    state: ExecutionState
    operation: str
    client_order_id: int | None = None
    reference: str | None = None
    message: str
    reconciled: bool = False
    details: dict[str, Any] = Field(default_factory=dict)
    protection: ProtectionEvidence | None = None
    last_checked_at_ms: int | None = None
    confirmation_evidence: Literal[
        "NONE", "BACKEND_REFERENCE", "MATCHED_ACCOUNT_POSITION",
        "POSITION_ABSENT_IN_ACCOUNT_SNAPSHOT", "MATCHED_ORDER_FIELDS",
        "CANCELLED_ORDER_RECORD", "MATCHED_PENDING_ORDER", "API_REJECTION",
        "MATCHED_POSITION_PROTECTION", "LOCAL_GUARD_REJECTION", "MATCHED_POSITION_REDUCTION",
    ] = "NONE"
    next_safe_action: Literal[
        "NONE", "CHECK_EXECUTION_STATUS", "REVIEW_REJECTION", "MANUAL_REVIEW",
    ] = "CHECK_EXECUTION_STATUS"
    reconciliation_attempts: int = Field(default=0, ge=0)
    retry_after_seconds: int | None = None
    last_check_error: str | None = None

    @model_validator(mode="after")
    def set_terminal_action(self) -> Self:
        if self.state == ExecutionState.EXECUTED:
            self.next_safe_action = "NONE"
            self.retry_after_seconds = None
        elif self.state == ExecutionState.REJECTED:
            self.next_safe_action = "REVIEW_REJECTION"
            self.retry_after_seconds = None
        return self


class ExecutionResult(ExecutionOutcome):
    intent_id: str


class ClientOrderExecution(ExecutionOutcome):
    client_order_id: int
