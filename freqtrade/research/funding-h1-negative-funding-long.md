# H1: mid-cap negative-funding long — config 1 of 3

Pre-registered 2026-12-11 before any run. Rules come from the observation in
[funding-rate-observation.md](funding-rate-observation.md); nothing below was
tuned on backtest results.

## Rules (config 1)

- Data: Binance USD-M `*USDT` perps, 8h bars, delisted included (panel from
  `funding/build_panel.py`). Decisions on 8h boundaries (00/08/16 UTC).
- Universe at t: alive (8h bar has quote volume > 0) and rank 21-60 by
  trailing 30d quote volume among alive symbols (point-in-time).
- Entry signal at t: funding settled in (t-8h, t] is < 0 and lower than at
  least 95% of the symbol's previous 270 settlements (90d, min 90).
- Entry: long the perp at the 8h open at t. Exit: open at t + 21 bars (7d),
  fixed. If the perp is delisted during the hold, exit at its last price.
- Sizing: 10 slots, 1x, no leverage. A new position gets 1/10 of current
  mark-to-market equity, only if a slot is free and the symbol is not
  already held. More signals than free slots: lowest funding first. Cash
  earns nothing.
- Funding: each settlement during the hold, the long pays
  funding x position notional (receives when funding < 0).
- Fees: policy 0.5% per side (governs pass/fail); also reported at
  0.15% per side (0.1% fee + 0.05% slippage).
- In-sample 2020-01-01..2024-03-31. Out-of-sample 2024-04-01 onward, run
  once only if IS passes.
- Pass rule (existing screening rule): Sharpe above BTC buy-and-hold and at
  least 10 round trips. Sharpe = sqrt(365) x mean/std of daily
  mark-to-market returns, same for strategy and benchmarks.

## Benchmarks

- BTC buy-and-hold (BTCUSDT perp price, no funding, no fees).
- Random mid-cap long: same engine and same entry times and counts as the
  strategy, but symbols drawn at random from that time's mid-cap universe
  (not already held); same 7d hold, fees and funding. 200 seeds; report the
  median and where the strategy ranks.

## Results, config 1 in-sample (run 2026-12-11) — FAIL

Script: `funding/backtest_h1.py`, full output: [funding/results_h1_is.md](funding/results_h1_is.md).
Engine check: every trade return was recomputed independently from prices
and funding (match within float tolerance); 1,227 trades on 178 symbols,
6 crossed a delisting.

| fee | return | Sharpe | max DD | trades | mean trade | random mid-cap median (return / Sharpe) | Sharpe rank vs 200 random |
|---|---|---|---|---|---|---|---|
| policy 0.5%/side | +58.3% | 0.51 | 83.6% | 1227 | +1.27% | -55.7% / 0.05 | above all 200 |
| 0.15%/side | +272.0% | 0.79 | 71.3% | 1227 | +1.98% | +4.3% / 0.35 | above all 200 |
| BTC hold | +868.7% | 1.14 | 76.7% | | | | |

Mean trade is after fees and incl. funding; the median trade is negative
(returns are right-skewed). By year at policy fee: 2020 +87%, 2021 +71%,
2022 -75%, 2023 +53%, 2024Q1 +31%.

**Verdict:** fails the screening rule (Sharpe 0.51 < BTC 1.14) at both fee
levels, so OOS was not run. The signal does carry information *relative to
other mid caps* (beats every random mid-cap long with the same timing), but
holding mid-cap longs is a worse asset than BTC over this window and the
2022 drawdown (-84%) is the same as or worse than BTC's. 1 of 3 configs used.

Possible config 2 (not run, needs jia's call): keep the same entries but
hedge each position with an equal-notional BTCUSDT perp short, to keep the
relative edge and drop the mid-cap beta.

## Config 2 (pre-registered 2026-12-11, before running): BTC-hedged

jia approved. Everything in config 1 stays the same (universe, signal,
entry/exit times, 10 slots, 1/10 equity per long, lowest funding first,
fees 0.5%/side policy and 0.15%/side). Added:

- At each long entry, open a BTCUSDT perp short with the same notional as
  the long at entry, and close it at the same bar as the long exit.
- The short leg pays fees on entry and exit at the same rate as the long,
  and receives BTC funding x short notional at each settlement (pays when
  BTC funding < 0). Short P&L is settled in cash at exit and marked to
  market daily. No rebalancing of the hedge during the 7 days.
- Gross exposure is up to 2x equity (10 longs + 10 shorts at 1/10 each);
  margin is assumed sufficient (no liquidation modelled).
- Random benchmark is hedged the same way. Pass rule unchanged: Sharpe above
  BTC buy-and-hold and >= 10 round trips; OOS once only if IS passes.

## Results, config 2 in-sample (run 2026-12-11) — FAIL

Full output: [funding/results_h1_cfg2_is.md](funding/results_h1_cfg2_is.md).
Engine check: config 1 reproduced exactly with the hedge off, and every
hedged trade was recomputed independently (both legs, fees, funding).

| fee | return | Sharpe | max DD | mean trade | random hedged median (return / Sharpe) |
|---|---|---|---|---|---|
| policy 0.5%/side | -85.3% | -0.64 | 91.7% | -1.09% | -96.0% / -1.52 |
| 0.15%/side | -17.0% | 0.16 | 68.5% | +0.32% | -77.7% / -0.59 |
| BTC hold | +868.7% | 1.14 | 76.7% | | |

**Verdict:** fails badly; OOS not run. Removing beta leaves a relative
edge of about +1.25% per trade over a random hedged mid-cap (mean trade
-1.09% vs -2.34% at 0.5%/side, +0.32% vs -0.94% at 0.15%/side; 30 random
seeds). But the hedged trade only earns about +0.9% per week before fees,
while four fee legs cost 2.0% per round trip at the policy fee (0.6% at
0.15%/side), and a random mid-cap minus BTC loses ~0.3% per week before fees
(alts lagged BTC in this window).
2 of 3 configs used. Recommendation: do not spend config 3; the idea has
no realistic path to beat BTC buy-and-hold on Sharpe.
