from __future__ import annotations

import math
import time
from collections.abc import Callable
from typing import Any

from .models import Freshness, HistoricalBars
from .price_session import PriceStreamSession
from .trader_client import PERIOD_DURATION


class ObservedPriceSession(PriceStreamSession):
    """Track when the local process received the last update for each contract."""

    def __init__(
        self, *args: Any, wall_clock: Callable[[], float] = time.time, **kwargs: Any
    ) -> None:
        super().__init__(*args, **kwargs)
        self._wall_clock = wall_clock
        self._observations: dict[str, tuple[float, int]] = {}

    def _record_price_update(self, event: Any) -> None:
        # The pinned client registers this hook with its public price listener.
        super()._record_price_update(event)
        observation = (self._clock(), int(self._wall_clock() * 1000))
        for contract in getattr(event, "contract_codes", ()):
            self._observations[str(contract).strip().upper()] = observation

    def quote_freshness(self, contract: str, max_age_seconds: float) -> Freshness:
        now = int(self._wall_clock() * 1000)
        observation = self._observations.get(contract.strip().upper())
        if observation is None:
            return Freshness(checked_at_ms=now, reason="No update observed for this contract.")
        received, timestamp = observation
        age = self._clock() - received
        if not math.isfinite(age) or age < 0:
            return Freshness(checked_at_ms=now, reason="Receive-time clock is inconsistent.")
        fresh = age <= max_age_seconds
        return Freshness(
            status="FRESH" if fresh else "STALE",
            checked_at_ms=now,
            timestamp_ms=timestamp,
            age_seconds=age,
            max_age_seconds=max_age_seconds,
            timestamp_basis="LOCAL_RECEIVE_TIME",
            reason="Recent update observed." if fresh else "No recent update for this contract.",
        )

    async def close(self) -> None:
        try:
            await super().close()
        finally:
            self._observations.clear()


def assess_bars(
    contract: str,
    period_type: int,
    count: int,
    bars: list[dict[str, Any]],
    *,
    now: float,
    grace_seconds: float,
) -> HistoricalBars:
    checked_at = int(now * 1000)
    freshness = Freshness(checked_at_ms=checked_at)
    result = HistoricalBars(
        contract=contract, period_type=period_type, requested_count=count,
        bars=bars, freshness=freshness,
    )
    if not bars:
        freshness.status = "UNAVAILABLE"
        freshness.reason = "No completed historical bars available."
        return result
    if period_type == 5:
        # A calendar month cannot safely use the dependency's 31-day approximation.
        freshness.reason = "Calendar-month completion and freshness cannot be verified."
        return result
    duration = PERIOD_DURATION.get(period_type)
    if duration is None:
        freshness.reason = "Unsupported bar period."
        return result
    seconds = duration.total_seconds()
    times: list[int] = []
    for bar in bars:
        timestamp = bar.get("time_ms")
        if not isinstance(timestamp, int) or isinstance(timestamp, bool) or timestamp < 0:
            freshness.reason = "Invalid bar timestamp."
            return result
        values = [bar.get(key) for key in ("open", "high", "low", "close")]
        if not all(
            isinstance(value, (int, float)) and not isinstance(value, bool)
            and math.isfinite(value) for value in values
        ):
            freshness.reason = "Invalid bar price."
            return result
        open_, high, low, close = (float(bar[key]) for key in ("open", "high", "low", "close"))
        if not low <= min(open_, close) <= max(open_, close) <= high:
            freshness.reason = "Inconsistent bar price range."
            return result
        times.append(timestamp)
    if times != sorted(set(times)):
        freshness.reason = "Bar timestamps are duplicated or out of order."
        return result
    result.irregular_intervals = sum(
        end - start != int(seconds * 1000)
        for start, end in zip(times, times[1:], strict=False)
    )
    ended_at = times[-1] / 1000 + seconds
    age = now - ended_at
    if age < 0:
        freshness.reason = "The latest bar is not completed at the adapter's clock time."
        return result
    limit = seconds + grace_seconds
    fresh = age <= limit
    freshness.status = "FRESH" if fresh else "STALE"
    freshness.timestamp_ms = int(ended_at * 1000)
    freshness.timestamp_basis = "BAR_END_TIME"
    freshness.age_seconds = age
    freshness.max_age_seconds = limit
    freshness.reason = (
        "Recent completed bar available." if fresh else "Latest completed bar is old."
    )
    return result
