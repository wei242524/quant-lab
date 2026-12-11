# DVOL + RSI mean reversion (BTC/USDT 4h) — rejected

**Hypothesis:** when the market panics (high Deribit BTC DVOL) and BTC is
oversold (low RSI), selling is overdone and price bounces.

**Fixed for all configs:** Binance spot BTC/USDT 4h, long only, all-in, one
position, exit when RSI(14) > 50 or at a 10% stop loss, 0.5% fee per side.
In-sample 2021-04-01 to 2024-04-01 (DVOL starts 2021-03-24); out-of-sample
2024-04-01 to 2026-11-30, opened once, only for a config that passed.

**Screening rule:** Sharpe above BTC buy and hold, and at least 10 round trips.
Sharpe is annualised (sqrt 365) from daily mark-to-market equity, the same way
for the strategy and for BTC.

## Configs (3 of 3 used)

| # | Entry | Strategy class |
|---|---|---|
| 1 | DVOL > 70 and RSI(14) < 30 | `DvolRsi` |
| 2 | close > 200-day SMA (previous day), DVOL > trailing 90-day 80th percentile, RSI(14) < 30 | `DvolRsiV2` |
| 3 | as config 2 with RSI(14) < 35 and the 70th percentile | `DvolRsiV3` |

## Results

| | Return | Sharpe | Max drawdown | Trades | Stop losses | Screen |
|---|---|---|---|---|---|---|
| IS config 1 | -75.3% | -1.35 | 77.8% | 44 | 18 | fail (Sharpe) |
| IS config 2 | +14.3% | 1.05 | 0% | 3 | 0 | fail (trades) |
| IS config 3 | +25.6% | 0.92 | 8.9% | 10 | 0 | pass |
| IS BTC hold | +18.6% | 0.40 | 76.6% | | | |
| OOS config 3 | -11.1% | -0.36 | 18.2% | 18 | 2 | fail |
| OOS BTC hold | -14.4% | 0.10 | 53.0% | | | |

## What we learned

- Without a trend filter, buying panic dips in a bear market (2022) is
  catching a falling knife: stop losses dominate.
- The 200-day filter removes those losses but leaves very few trades; config 3
  passed the trade minimum by exactly one trade.
- Out of sample, wins were small (median about +0.7%) while 1% round-trip fees
  and two 10.9% stop losses (2025-10-10 crash, 2026-11-09) erased them.
- A fixed DVOL level (70) is not stable: DVOL > 70 for 49% of in-sample hours
  but 2.6% after 2024-04. Use relative thresholds for volatility signals.

**Verdict:** rejected. All three configs are used; do not retune on the
out-of-sample period. A new idea needs a new hypothesis, not a fourth config.
