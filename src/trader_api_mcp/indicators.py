"""Completed-candle calculation contract for tools, charts and alert consumers."""

from __future__ import annotations

import math
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator
from talipp.indicators import EMA, RSI, SMA  # type: ignore[import-untyped]
from trader_api_examples.api import PERIOD_DURATION

from .market_data import assess_bars
from .models import Freshness, HistoricalBars

Window = Annotated[int, Field(strict=True, ge=2, le=250)]


class IndicatorSpec(BaseModel):
    model_config = ConfigDict(extra="forbid")

    kind: Literal["RSI", "SMA", "EMA"]
    period: Window


class AnalysisRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    contract: str = Field(min_length=1, max_length=64, pattern=r"^[A-Za-z0-9_.-]+$")
    period_type: int = Field(default=1, strict=True, ge=1, le=20)
    count: int = Field(default=200, strict=True, ge=1, le=1000)
    offset: int = Field(default=0, strict=True, ge=0, le=999)
    output_count: int = Field(default=2, strict=True, ge=1, le=50)
    indicators: list[IndicatorSpec] = Field(
        default_factory=lambda: [
            IndicatorSpec(kind="RSI", period=14),
            IndicatorSpec(kind="SMA", period=10),
            IndicatorSpec(kind="SMA", period=20),
            IndicatorSpec(kind="EMA", period=10),
            IndicatorSpec(kind="EMA", period=20),
        ],
        min_length=1,
        max_length=6,
    )
    rsi_oversold: float = Field(default=30, strict=True, ge=0, le=100, allow_inf_nan=False)
    rsi_overbought: float = Field(default=70, strict=True, ge=0, le=100, allow_inf_nan=False)

    @model_validator(mode="after")
    def validate_window(self) -> AnalysisRequest:
        if self.count + self.offset > 1000:
            raise ValueError("count + offset must not exceed the 1000-bar history window.")
        if self.rsi_oversold >= self.rsi_overbought:
            raise ValueError("rsi_oversold must be below rsi_overbought.")
        keys = [(item.kind, item.period) for item in self.indicators]
        if len(keys) != len(set(keys)):
            raise ValueError("Duplicate indicator kind/period.")
        self.contract = self.contract.upper()
        return self


class IndicatorPoint(BaseModel):
    time_ms: int
    value: float | None


class IndicatorValues(BaseModel):
    spec: IndicatorSpec
    required_bars: int
    missing_warmup_bars: int
    first_value_time_ms: int | None = None
    points: list[IndicatorPoint] = Field(default_factory=list)
    current_condition: Literal["OVERSOLD", "OVERBOUGHT", "NEUTRAL"] | None = None


class Crossover(BaseModel):
    kind: Literal["SMA", "EMA"]
    fast_period: int
    slow_period: int
    time_ms: int
    direction: Literal["CROSS_ABOVE", "CROSS_BELOW", "NONE"]


class IndicatorAnalysis(BaseModel):
    request: AnalysisRequest
    status: Literal["READY", "LIMITED", "UNAVAILABLE", "ERROR"] = "UNAVAILABLE"
    source: Literal["CHART_SERVER"] = "CHART_SERVER"
    input_field: Literal["close"] = "close"
    fetched_count: int = 0
    available_count: int = 0
    first_input_time_ms: int | None = None
    last_completed_time_ms: int | None = None
    freshness: Freshness = Field(default_factory=Freshness)
    irregular_intervals: int = 0
    issues: list[str] = Field(default_factory=list)
    current_conditions_available: bool = False
    next_offset: int | None = None
    next_count: int | None = None
    indicators: list[IndicatorValues] = Field(default_factory=list)
    crossovers: list[Crossover] = Field(default_factory=list)


class AnalysisBatch(BaseModel):
    engine: Literal["talipp"] = "talipp"
    engine_version: Literal["2.7.0"] = "2.7.0"
    convention: str = (
        "Close prices; SMA arithmetic mean; EMA alpha=2/(n+1), SMA seed; "
        "RSI Wilder smoothing with n-change arithmetic seed (n+1 closes), "
        "zero average loss yields 100 including flat input. Each window seeds independently."
    )
    results: list[IndicatorAnalysis]


def analyze_completed_bars(
    request: AnalysisRequest,
    history: HistoricalBars,
) -> IndicatorAnalysis:
    """Never interpolate gaps or turn unverified history into current conditions."""
    result = IndicatorAnalysis(request=request, fetched_count=len(history.bars))
    # UNKNOWN includes invalid OHLC, unordered times and unverified bar completion.
    if history.freshness.status not in {"FRESH", "STALE"}:
        result.freshness = history.freshness
        result.issues = [history.freshness.reason or "Completed history is unverified."]
        return result
    stop = max(0, len(history.bars) - request.offset)
    selected = history.bars[max(0, stop - request.count) : stop]
    result.available_count = len(selected)
    if not selected:
        result.freshness = Freshness(
            status="UNAVAILABLE",
            checked_at_ms=history.freshness.checked_at_ms,
            reason="No completed candles at the requested offset.",
        )
        result.issues = [result.freshness.reason or "No history."]
        return result
    # Reassess the selected page, not the newer tail omitted by an offset.
    checked_at = history.freshness.checked_at_ms
    if checked_at is None:
        result.issues = ["History assessment time is unavailable."]
        return result
    seconds = PERIOD_DURATION[request.period_type].total_seconds()
    grace = max(0.0, (history.freshness.max_age_seconds or seconds) - seconds)
    page = assess_bars(
        request.contract,
        request.period_type,
        request.count,
        selected,
        now=checked_at / 1000,
        grace_seconds=grace,
    )
    result.freshness = page.freshness
    result.irregular_intervals = page.irregular_intervals
    if page.freshness.status not in {"FRESH", "STALE"}:
        result.issues = [page.freshness.reason or "Invalid completed candles."]
        return result
    times = [int(bar["time_ms"]) for bar in selected]
    closes = [float(bar["close"]) for bar in selected]
    result.first_input_time_ms = times[0]
    result.last_completed_time_ms = times[-1]
    if len(selected) < request.count:
        result.issues.append("INCOMPLETE_LOOKBACK")
    if request.offset:
        result.issues.append("HISTORICAL_OFFSET")
    if page.freshness.status == "STALE":
        result.issues.append("STALE_TAIL")
    if page.irregular_intervals:
        result.issues.append("INTERVAL_BREAKS_SESSION_CAUSE_UNKNOWN")
    if (
        len(history.bars) == request.count + request.offset
        and request.count + request.offset < 1000
    ):
        result.next_offset = request.count + request.offset
        result.next_count = min(request.count, 1000 - result.next_offset)

    calculated: dict[tuple[str, int], list[float | None]] = {}
    for spec in request.indicators:
        required = spec.period + (1 if spec.kind == "RSI" else 0)
        indicator = {"RSI": RSI, "SMA": SMA, "EMA": EMA}[spec.kind](
            period=spec.period,
            input_values=closes,
        )
        values = [float(value) if value is not None else None for value in indicator]
        if any(value is not None and not math.isfinite(value) for value in values):
            result.status = "ERROR"
            result.issues.append("NONFINITE_CALCULATION")
            result.indicators = []
            return result
        calculated[(spec.kind, spec.period)] = values
        missing = max(0, required - len(selected))
        if missing:
            result.issues.append(f"INSUFFICIENT_WARMUP:{spec.kind}:{spec.period}")
        result.indicators.append(
            IndicatorValues(
                spec=spec,
                required_bars=required,
                missing_warmup_bars=missing,
                first_value_time_ms=times[required - 1] if not missing else None,
                points=[
                    IndicatorPoint(time_ms=timestamp, value=value)
                    for timestamp, value in list(zip(times, values, strict=True))[
                        -request.output_count :
                    ]
                ],
            )
        )
    moving_kinds: tuple[Literal["SMA", "EMA"], ...] = ("SMA", "EMA")
    for kind in moving_kinds:
        periods = sorted(period for name, period in calculated if name == kind)
        for index, fast in enumerate(periods):
            for slow in periods[index + 1 :]:
                fast_values, slow_values = calculated[(kind, fast)], calculated[(kind, slow)]
                previous_fast, current_fast = fast_values[-2:] if len(times) >= 2 else [None, None]
                previous_slow, current_slow = slow_values[-2:] if len(times) >= 2 else [None, None]
                if (
                    previous_fast is None
                    or current_fast is None
                    or previous_slow is None
                    or current_slow is None
                ):
                    result.issues.append(f"CROSSOVER_WARMUP:{kind}:{fast}:{slow}")
                    continue
                if result.issues:
                    continue
                previous = previous_fast - previous_slow
                current = current_fast - current_slow
                result.crossovers.append(
                    Crossover(
                        kind=kind,
                        fast_period=fast,
                        slow_period=slow,
                        time_ms=times[-1],
                        direction="CROSS_ABOVE"
                        if previous <= 0 < current
                        else "CROSS_BELOW"
                        if previous >= 0 > current
                        else "NONE",
                    )
                )
    result.current_conditions_available = not result.issues
    result.status = "LIMITED" if result.issues else "READY"
    if result.issues:
        result.crossovers = []
        return result
    for item in result.indicators:
        last = item.points[-1].value
        if item.spec.kind == "RSI" and last is not None:
            item.current_condition = (
                "OVERSOLD"
                if last <= request.rsi_oversold
                else "OVERBOUGHT"
                if last >= request.rsi_overbought
                else "NEUTRAL"
            )
    return result
