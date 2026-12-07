from __future__ import annotations

import math
import re
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from .models import Freshness, HistoricalBars

PERIOD_LABELS = {
    1: "M1", 11: "M2", 12: "M3", 13: "M4", 6: "M5", 14: "M6", 15: "M10",
    16: "M12", 7: "M15", 17: "M20", 8: "M30", 2: "H1", 9: "H2", 18: "H3",
    10: "H4", 19: "H8", 20: "H12", 3: "D1", 4: "W1",
}


class ChartRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    contract: str = Field(min_length=1, max_length=64)
    period_type: int = 1
    count: int = Field(default=200, ge=2, le=1000)

    @field_validator("contract")
    @classmethod
    def validate_contract(cls, value: str) -> str:
        value = value.strip().upper()
        if re.fullmatch(r"[A-Z0-9_.-]{1,64}", value) is None:
            raise ValueError("Use an exact account API contract code.")
        return value

    @field_validator("period_type")
    @classmethod
    def validate_period(cls, value: int) -> int:
        if value not in PERIOD_LABELS:
            raise ValueError("Unsupported chart period; calendar-month completion is unverified.")
        return value


class ChartCandle(BaseModel):
    time: int
    open: float
    high: float
    low: float
    close: float


class CandleChart(BaseModel):
    request: ChartRequest
    status: Literal["AVAILABLE", "UNAVAILABLE"] = "UNAVAILABLE"
    source: Literal["CHART_SERVER"] = "CHART_SERVER"
    freshness: Freshness = Field(default_factory=Freshness)
    candles: list[ChartCandle] = Field(default_factory=list)
    irregular_intervals: int = 0
    warnings: list[str] = Field(default_factory=list)


class ChartView(BaseModel):
    url: str
    delivery: Literal["LOCAL_BROWSER_ONLY"] = "LOCAL_BROWSER_ONLY"
    native_host_display: Literal["NOT_VERIFIED"] = "NOT_VERIFIED"
    request: ChartRequest
    status: Literal["AVAILABLE", "UNAVAILABLE"]
    bar_count: int
    freshness: Freshness
    warnings: list[str]


def chart_data(request: ChartRequest, history: HistoricalBars) -> CandleChart:
    result = CandleChart(
        request=request, freshness=history.freshness,
        irregular_intervals=history.irregular_intervals,
    )
    if (history.contract != request.contract or history.period_type != request.period_type
            or len(history.bars) > request.count):
        result.warnings.append("History did not match the requested series.")
        return result
    if history.freshness.status not in {"FRESH", "STALE"}:
        result.warnings.append("Completed history could not be validated.")
        return result
    previous = -1
    candles: list[ChartCandle] = []
    for bar in history.bars:
        timestamp = bar.get("time_ms")
        values = [bar.get(key) for key in ("open", "high", "low", "close")]
        if (type(timestamp) is not int or timestamp < 0 or timestamp % 1000
                or timestamp <= previous or not all(
                    isinstance(value, (int, float)) and not isinstance(value, bool)
                    and math.isfinite(value) and value > 0
                    for value in values
                )):
            result.warnings.append("Invalid candle values or timestamps; no candles displayed.")
            return result
        candle = ChartCandle(time=timestamp // 1000, **{key: bar[key] for key in (
            "open", "high", "low", "close",
        )})
        if not candle.low <= min(candle.open, candle.close) <= max(
            candle.open, candle.close,
        ) <= candle.high:
            result.warnings.append("Invalid candle range; no candles displayed.")
            return result
        candles.append(candle)
        previous = timestamp
    if not candles:
        result.warnings.append("No completed candles returned.")
        return result
    result.status = "AVAILABLE"
    result.candles = candles
    if history.freshness.status == "STALE":
        result.warnings.append("Historical snapshot is stale; it is not a live quote.")
    if history.irregular_intervals:
        result.warnings.append("Interval breaks are present; no candles were filled or inferred.")
    if len(result.candles) < request.count:
        result.warnings.append("Fewer completed candles were returned than requested.")
    return result
