# ICT liquidity sweep + bullish FVG (BTC/USDT 1h) — config 1 failed

**Rules (fixed before running), class `IctSweepFvg`:**
1. Sweep: low < lowest low of the previous 20 candles and close back above it.
2. Within the next 10 candles, the first bullish FVG (high[j-2] < low[j])
   with low[j] above the sweep low.
3. Buy limit at the top of the gap (low[j]), placed at the close of candle j;
   cancelled if unfilled after 10 candles.
4. Stop at the sweep low; take profit at 2R (R = entry - sweep low, in price).
One position at a time, all-in. In-sample 2020-01-01 to 2024-01-01.

## Results (in-sample)

| | Return | Sharpe (daily) | Max underwater | Trades | Win rate |
|---|---|---|---|---|---|
| Fee 0.5% per side (policy) | -88.5% | -1.23 | 93.9% | 322 | 37.6% |
| Fee 0.1% per side | +49.7% | 0.46 | 61.2% | 322 | 39.8% |
| BTC buy and hold | +491.8% | 1.02 | 76.6% | | |

127 take profits, 192 stop losses, 87 setups cancelled unfilled.
Fails the screen at both fee levels (Sharpe below BTC). Out of sample not run.

## Why

- Stops are tight: median R is 1.39% of price, and 30% of setups have R < 1%.
  A 0.5% fee per side costs about 0.7R per round trip, which wipes out the
  small positive edge (about 40% wins at 2R).
- By year at 0.1% fee: 2020 +1489 USDT, 2021 -75, 2022 -758, 2023 -166.
  The edge came from the 2020 bull run and did not persist.

Budget left for this idea: 2 configs. A useful next config would require a
minimum R (for example R >= 2% of price) so fees are small relative to risk.
