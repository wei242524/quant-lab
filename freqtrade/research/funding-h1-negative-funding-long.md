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
