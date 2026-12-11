# Screening policy (Freqtrade workspace)

Applies to every idea tested from 2026-12-11 on. Ideas rejected before this
date keep their old results; they are not re-scored.

## Costs (decided by jia, 2026-12-11)

Cost per side = exchange fee + slippage, charged on traded notional,
by the tier of the instrument at the time of the trade:

| Tier | Definition | Cost per side |
|---|---|---|
| large | top 20 by trailing 30-day quote volume among the instruments of that market (Binance spot USDT pairs, or Binance USD-M USDT perps), computed point-in-time | 0.15% (0.1% fee + 0.05% slippage) |
| small | everything else | 0.5% |

BTC and ETH are always large. In a strategy that trades several
instruments, each leg pays the cost of its own tier. Perp funding is
modelled separately, never folded into the cost.

## Screening rules (unchanged)

- Each idea gets at most 3 configs. Rules for a config are written down
  and committed before it runs.
- In-sample first. Pass = Sharpe above BTC buy-and-hold over the same
  window (sqrt(365) x mean / std of daily mark-to-market returns, computed
  the same way for both) and at least 10 round trips.
- Out-of-sample is run once, only for a config that passed in-sample, and
  is never used for tuning. Default windows for BTC strategies:
  IS 2020-01-01..2024-01-01, OOS 2024-01-01..2026-12-01. Ideas that need
  data starting later state their own windows before running.
