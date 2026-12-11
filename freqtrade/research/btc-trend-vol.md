# BTC daily trend + volatility targeting — config 1 of 3

Pre-registered 2026-12-11 before any run. Backlog item #1 of the strategy
direction doc. Goal: Sharpe above BTC buy-and-hold with a smaller drawdown,
by being out of BTC in downtrends and holding less of it when it is wild.
Costs follow [../POLICY.md](../POLICY.md): BTC is large tier, 0.15% per side.

## Rules (config 1)

- Data: Binance spot BTCUSDT daily candles (UTC), data.binance.vision.
  Indicators warm up on 2019 data.
- At each daily close d:
  - trend_d = close_d > SMA(200) of daily closes up to and including d
  - vol_d = std of the last 30 daily log returns x sqrt(365)
  - target_d = min(1, 0.40 / vol_d) if trend_d else 0  (40% annualised
    vol target, long only, no leverage, cash earns nothing)
- Trade at the close of d (BTC trades 24/7, so this is the next day's
  open), only when one of:
  - target is 0 and the position is not (trend exit), or
  - position is 0 and target is not (trend entry), or
  - |target - position| >= 0.10 (rebalance band, keeps turnover low).
- Cost: 0.15% of traded notional (|change in weight| x equity) per trade.
- Round trip = from a trend entry to the next trend exit.
- In-sample 2020-01-01..2024-01-01 (same as the earlier BTC tests);
  out-of-sample 2024-01-01..2026-12-01, once, only if IS passes.
- Pass: Sharpe (sqrt 365, daily mark-to-market) above BTC buy-and-hold and
  at least 10 round trips. Max drawdown is reported next to BTC's.
