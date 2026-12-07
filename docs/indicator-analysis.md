# Indicator analysis

Ask your AI host: "Calculate RSI(14), SMA(20) and EMA(20) for USDJPY M1 using
200 completed candles. Show data quality and do not trade." Use the exact API
contract code returned for your account, which can differ from a terminal label.

The read-only `analyze_indicators` tool performs the calculation. A live quote is
not an indicator input. No order, approval, journal or quote stream is created.

```json
{
  "requests": [{
    "contract": "USDJPY", "period_type": 1, "count": 200,
    "indicators": [
      {"kind": "RSI", "period": 14},
      {"kind": "SMA", "period": 20},
      {"kind": "EMA", "period": 20}
    ]
  }]
}
```

## Inputs and bounds

One call accepts 1-4 contract/period requests, each with 1-6 distinct indicator
kind/period pairs. Indicator periods are integers 2-250. Defaults are RSI(14),
SMA(10/20) and EMA(10/20); matching moving-average pairs produce crossovers.
`rsi_oversold=30` and `rsi_overbought=70` are inclusive thresholds, configurable
within 0-100 with oversold strictly below overbought.

Use ChartServer period codes: 1=M1, 2=H1, 3=D1, 4=W1, 5=calendar month,
6=M5, 7=M15, 8=M30, 9=H2, 10=H4, 11=M2, 12=M3, 13=M4, 14=M6,
15=M10, 16=M12, 17=M20, 18=H3, 19=H8, 20=H12. Calendar-month completion
cannot be verified by the current client, so monthly analysis is unavailable.

`count` selects 1-1000 completed candles. `offset` skips the newest completed
candles; `count + offset` cannot exceed 1000. The existing history client can
read the latest bounded window, not arbitrary anchored date ranges. Each page
fetches `count + offset` bars and selects the older portion. `next_offset` and
`next_count`, when present, describe the next request within that limit, not a
guarantee of more source history. Paging is relative to the latest read and can
move when new bars arrive; compare actual timestamps across pages. Pages are not
automatically stitched or used as recursive indicator state.

`output_count` defaults to 2 and permits 1-50 output points per indicator.
All selected candles are calculation inputs, even when output is shorter.

## Calculation conventions

The engine is pinned to [`talipp 2.7.0`](https://pypi.org/project/talipp/2.7.0/),
a pure-Python library with no runtime dependencies. Its
[MIT license](https://github.com/nardew/talipp/blob/2.7.0/LICENSE) is compatible
with this repository's Apache-2.0 license; it is installed as a dependency,
not vendored. The package supports Python >=3.8; our supported runtime starts
at Python 3.12 and is verified by this repository's install checks.

All calculations use unrounded completed-candle **close** prices in ascending
timestamp order, starting at `first_input_time_ms`. Each request seeds a new
calculation; EMA/RSI can differ from a terminal seeded with a longer history.
The reported warm-up is the mathematical minimum, not a claim of convergence.

| Indicator | Convention | First non-null value |
| --- | --- | --- |
| SMA(n) | Arithmetic mean of the last n closes | nth close |
| EMA(n) | SMA of the first n closes as seed, then alpha=2/(n+1) | nth close |
| RSI(n) | Arithmetic averages of the first n changes; subsequent Wilder smoothing with alpha=1/n | (n+1)th close |

RSI returns 100 when average loss is zero, including a flat series; loss-only
input returns 0. This follows the pinned library, and may differ from libraries
that assign 50 to flat inputs. See the upstream
[RSI](https://github.com/nardew/talipp/blob/2.7.0/talipp/indicators/RSI.py) and
[EMA](https://github.com/nardew/talipp/blob/2.7.0/talipp/indicators/EMA.py) implementations.

Every same-kind moving-average pair uses the smaller period as fast and the
larger as slow. `CROSS_ABOVE` means previous fast <= slow and latest fast > slow;
`CROSS_BELOW` reverses those inequalities. Otherwise it is `NONE`. A crossover
needs two non-null values from both averages, one more candle than the slower
average's minimum. RSI conditions describe the latest value, not a trade signal.

## Results and data quality

`AnalysisBatch.results` preserves input order and each original normalized
request. Every result includes source, selected candle count, fetched count,
input range (Unix milliseconds, candle **start** times), freshness using candle
**end** time, interval-break count, warm-up and timestamped output points.
The engine version and conventions accompany the batch. Source failures are
reported per series without exposing URLs or credentials.

| Status | Meaning |
| --- | --- |
| `READY` | Complete requested lookback, verified completion, fresh tail, continuous intervals and enough warm-up |
| `LIMITED` | Historical values available, with explicit stale-tail, offset, interval-break, short-lookback or warm-up issues |
| `UNAVAILABLE` | No selected history, invalid OHLC/order/timestamps, unverified completion or unsupported calendar semantics |
| `ERROR` | Source failure or non-finite calculation; no indicator values |

`current_conditions_available` is false for every limited/unavailable/error
result; RSI `current_condition` is null and crossovers are empty. Null is not a
neutral signal. Warm-up points are null, never zero-filled. No missing candle is
invented, interpolated or resampled. Historical values spanning an interval
break use the observed sequence only; a break can be a session closure, and its
cause remains unknown. Fresh data does not prove that the market is open.

The pure `analyze_completed_bars` function and typed request/result models in
`trader_api_mcp.indicators` are the shared calculation boundary for future
chart/alert consumers. Those consumers must preserve quality gates and seed
ranges. No chart, alert scheduler, MACD, Bollinger Bands or ATR is added here.
