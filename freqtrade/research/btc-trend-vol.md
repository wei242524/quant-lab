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

## Robustness grid (information only, not tuning; run 2026-12-11)

jia approved this check. Config 1 stays the candidate whatever the grid
shows. Script `btc_trend_vol/robustness.py`, full table
[btc_trend_vol/robustness.md](btc_trend_vol/robustness.md). Vol target 40%,
10pp band and 0.15%/side are kept for every cell.

| variant | IS Sharpe | IS return | IS max DD | OOS Sharpe | OOS return | OOS max DD |
|---|---|---|---|---|---|---|
| SMA 150 / vol 20 | 1.19 | +280% | 32% | 0.73 | +65% | 24% |
| SMA 150 / vol 30 | 1.20 | +283% | 31% | 0.70 | +61% | 25% |
| SMA 150 / vol 60 | 1.38 | +386% | 28% | 0.64 | +53% | 26% |
| SMA 200 / vol 20 | 1.02 | +204% | 45% | 0.67 | +59% | 25% |
| **SMA 200 / vol 30 (config 1)** | 1.00 | +195% | 46% | 0.67 | +59% | 25% |
| SMA 200 / vol 60 | 1.18 | +269% | 42% | 0.59 | +48% | 27% |
| SMA 250 / vol 20 | 0.97 | +189% | 45% | 0.49 | +36% | 32% |
| SMA 250 / vol 30 | 0.96 | +184% | 44% | 0.52 | +39% | 29% |
| SMA 250 / vol 60 | 1.12 | +249% | 43% | 0.40 | +26% | 30% |
| ensemble SMA 150/200/250, vol 30 | 1.09 | +226% | 39% | 0.66 | +55% | 24% |
| BTC hold | 1.00 | +488% | 77% | 0.48 | +41% | 53% |

**Reading:** config 1 is not a lucky cell; it sits in the middle of the
grid. Sharpe roughly matches or beats BTC in IS (7 of 9 cells at or above
1.00, the two misses are 0.96-0.97) and beats BTC in OOS in 8 of 9 cells
(the miss is SMA 250 / vol 60 at 0.40). Max drawdown is far below BTC's in
every cell (28-46% vs 77% IS, 24-32% vs 53% OOS), which is the robust part.
Slower trend filters (SMA 250) do worse in OOS. The pre-committed ensemble
lands close to config 1 with a somewhat smaller IS drawdown, so either is
a reasonable paper-trading candidate; the grid does not justify picking a
new winner.
