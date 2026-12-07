# Forex price-risk estimates

Use `estimate_trade_risk` for a proposed trade, without preparing an order:

```json
{"request": {"contract": "USDJPY", "side": "BUY", "amount": 10000, "stop_loss": 114.45}}
```

Use an exact API code returned for the account. The tool reads its contract
settings and a fresh account-specific quote. The quote is a hypothetical entry,
not a locked execution price: BUY uses ask and SELL uses bid. A BUY stop must be
below bid; a SELL stop must be above ask. These are scenarios for new trades,
not existing-position floating or realized P/L.

## Calculation basis

The initial supported product is a linear Forex contract explicitly reported as
`category=0`, with distinct `baseCurr` and `counterCurr`. Amounts are contract
units, not lots. The public [amount convention](https://mf-technologies.github.io/Developers-Platform/docs/fx-server/general-rest-api-information)
defines `amount = lots * contractSize`.

- BUY price loss: `amount * (entry ask - stop)`.
- SELL price loss: `amount * (stop - entry bid)`.
- The estimate is in the reported counter currency. For example, 10,000 USDJPY
  units at ask 115.05 and stop 114.45 give a price loss of 6,000 JPY.

This is the [linear Forex price-difference convention](https://www.oanda.com/us-en/trading/how-calculate-profit-loss/),
not a claim that the backend's settlement, fees or conversion match another broker.
Bullion, commodities, indices, crypto and contracts with ambiguous metadata return
unavailable. No product class is inferred from the symbol name.

## Absolute risk budget

```json
{"request": {"contract": "USDJPY", "side": "BUY", "stop_loss": 114.45,
             "risk_budget": 6000, "budget_currency": "JPY"}}
```

Supply a budget in the counter currency. The tool does not convert currencies,
use a guessed account currency or derive a percentage of equity. In particular,
`settleCurrency`, `displayCurrency` and `fixedSettlementExRate` do not establish
an authoritative per-field conversion contract.

Sizing divides the budget by the adverse price distance, then rounds down to
the reported minimum/increment grid. Positive `contractSize`, `minTradeLot`,
`minLotIncrementUnit`, `maxLotPerTrade`, `maxOrderLot`, `tradeLimitLot` and
`maxNetOpenPositionLot` are required; absent/zero caps are not unlimited.
It caps the amount by those reported quantities and by conservative remaining
headroom: net-position cap minus gross same-contract positions and working
orders. Opposite sides receive no netting credit; unrelated contracts stay
separate. These are observed quantity constraints, not a validation of daily
usage rules or a backend promise that an order will be accepted.

A budget below the minimum valid amount returns unavailable, not zero risk.
`amount` and `risk_budget` can be supplied together; check `loss_at_stop`,
`budget_amount` and `budget_loss_at_stop` independently. A failed portfolio read
or unavailable conversion can prevent sizing while leaving an independently
supported price-loss calculation available.

## Account and SL context

`get_risk_summary` retains reported margin metrics and separate per-contract
gross/net position and working-order quantities. `stop_loss_context` labels
positive summary SL prices as `REPORTED_LEVEL`. Absent, invalid or sentinel
values are `UNREPORTED`, not proof that the position has no protection.
Read canonical position detail and linked working orders to resolve that state.
Reported levels alone do not verify active broker protection. At most 100
position observations are included; counts and `omitted_count` describe coverage.

Inspect source start/completion times and quote freshness. Reads are non-atomic,
server account-state timestamps are unknown, and rules can change. Fees,
financing, slippage and gaps are excluded: actual loss may exceed the estimate.
No result guarantees affordability, a stop fill or permission to trade. The tool
creates no journal, intent or order; trading retains its separate approval flow.
