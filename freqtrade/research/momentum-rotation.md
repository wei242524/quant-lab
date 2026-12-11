# Momentum rotation on the 2017 top-30 universe

**Universe:** CMC 2017-12-31 top 30 that traded on Binance (28 coins,
delisted ones included), quant-lab snapshot `binance_1d_2017-10-10_2022-12-30`.
**Rule:** every ISO week's first daily bar, rank by 28-day return, hold the top N;
sell only when a coin leaves the top N. 0.5% fee per side.
In-sample (screening zone) 2018-01-01 to 2022-12-30.
**Screen:** Sharpe above BTC buy and hold, at least 10 round trips.

## Idea 1: plain rotation — rejected

| N | Return | Sharpe (daily) | Max underwater |
|---|---|---|---|
| 1 | -97.8% | 0.25 | 99.6% |
| 2 | -98.4% | -0.06 | 98.7% |
| 3 | -95.9% | -0.02 | 96.8% |

## Idea 2: rotation + BTC regime filter (config 1 of 3)

Hold only while BTC daily close > its 200-day SMA (bar just closed, fill at
next open); otherwise all cash. N = 3, chosen up front as the best of idea 1
and the most diversified (one bad coin hurts less).
Class `MomentumRotationRegime`.

| | Return | Sharpe (daily) | Max underwater | Trades |
|---|---|---|---|---|
| Regime, N=3 | -53.7% | 0.10 | 84.3% | 145 |
| Plain, N=3 | -95.9% | -0.02 | 96.8% | 327 |
| BTC hold | +24.1% | 0.44 | 81.2% | 1 |

Result: fail (Sharpe below BTC). Out of sample not run.

- The filter did its job in bear markets: no losing year in 2018 or 2022
  (regime on 40% of days, 29 switches).
- Losses came from 2019 (-636 USDT) and 2020: in choppy markets the top
  28-day gainers kept reversing (QTUM, NEO in July 2019 -32% to -37%).
- Caveat: the XEM trade of 2021-03 (-48.7%) includes the XYM airdrop drop,
  which the snapshot records but does not credit (record_only, fallback excess
  drop -30.2%). Crediting it would add about 90 USDT; the verdict holds.

Budget left for this idea: 2 configs.
