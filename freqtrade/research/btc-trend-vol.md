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

## Results, config 1 in-sample (run 2026-12-11) — PASS by a hair

Script: `btc_trend_vol/backtest.py`; output: [btc_trend_vol/results_is.md](btc_trend_vol/results_is.md).
BTC hold here (+487.7%) matches the earlier EmaCross run (+486%).

| | return | Sharpe | max DD |
|---|---|---|---|
| strategy | +195.2% | 1.0019 | 45.5% |
| BTC hold | +487.7% | 1.0018 | 76.6% |

14 round trips, 71 trades incl. rebalances, turnover 25x equity (~3.8%
total cost), mean weight 0.42. The Sharpe is a tie in practice (0.0001
above BTC); the rule says above, so it passes and OOS runs once.
Drawdown is 31 points smaller than BTC's, the stated goal; the return is
lower because the strategy holds 42% BTC on average.

## Results, config 1 out-of-sample 2024-01-01..2026-12-01 (run once) — PASS

Output: [btc_trend_vol/results_oos.md](btc_trend_vol/results_oos.md). No change
after IS. BTC hold here (+41.0%) matches the earlier EmaCross OOS run.

| | return | Sharpe | max DD |
|---|---|---|---|
| strategy | +59.3% | 0.67 | 24.6% |
| BTC hold | +41.0% | 0.48 | 53.0% |

15 round trips, 52 trades, mean weight 0.53. By year: 2024 +75% (BTC
+121%), 2025 -11.5% (BTC -6.3%), 2026 to Nov +2.8% (BTC -32%).

**Verdict: first idea to pass both IS and OOS** (config 1 of 3, no other
configs spent). Caveats: the IS Sharpe was only a tie with BTC, and most of
the OOS edge comes from sitting out the 2026 decline, so the result rests
on a handful of trend exits (15 per window). Its value is mainly the
halved drawdown at similar risk-adjusted return, not higher return.
