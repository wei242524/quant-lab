# Funding-rate observation (Binance USD-M perps) — exploratory, not a backtest

**Question:** does extreme funding predict forward returns, is the effect
stronger in smaller coins ("too small for institutions"), and does a
delta-neutral carry (spot long + perp short) survive costs?

**Status:** observation only. No strategy configs were used, nothing was
tuned for a strategy, and the screening budget is untouched. Only data up to
2024-03-31 was downloaded or looked at; 2024-04 onward stays a clean holdout
for any backtest that comes out of this.

## Data and method

- Source: data.binance.vision monthly archives, `futures/um` `fundingRate` and
  `klines/8h`, every `*USDT` symbol in the S3 listing (936 listed today, 290
  with data before 2024-04). Delisted perps are included.
- Gotcha: after delisting, Binance keeps printing flat zero-volume 8h bars
  (e.g. SRMUSDT through 2024). Bars with zero quote volume are treated as
  not tradable; forward returns that cross a delisting use the flat last
  price, so delisting losses are kept.
- Grid: 8h boundaries (00/08/16 UTC). Funding settled in (t-8h, t] is known
  at t; 4h/1h-interval symbols are summed into the 8h window. Entry = perp
  open at t, forward return = simple return to open at t+h.
- Tiers, point-in-time: rank by trailing 30d quote volume among alive
  symbols. large = top 20, mid = 21-60, small = 61+.
- "Own-history extreme": funding_t above 95% (99%) of the symbol's previous
  270 settlements (90d) and positive = HIGH; below 95% (99%) and negative =
  LOW. Needs at least 90 prior settlements.
- Excess return = return minus the equal-weight mean of all alive symbols at t.
- Stats: average per timestamp first, then Newey-West t-stat across
  timestamps (lag = horizon). About 100 cells are reported, so a few |t| > 2
  are expected by chance alone.

Scripts (in `funding/`): `fetch_funding.py` (download, ~5 min in the cloud),
`build_panel.py` (8h panel), `analyze_funding.py` (all tables). Full tables:
[funding/results.md](funding/results.md).

## Findings

1. **No simple contrarian edge on HIGH funding.** After the top 5% of own
   funding, mid and small coins have ~0 excess return at every horizon. A
   short after HIGH loses money even though it collects funding (7d: -3.5%
   mid, -3.1% small, before fees), because these coins keep rising with the
   market. Only large caps show negative excess (-2.2% over 7d, t -3.1), and
   a large-cap short still does not make money in absolute terms (-0.9%).
2. **Long after very negative funding is the one interesting pattern, and
   it is in mid caps.** Long after LOW p95, incl. funding received, before
   fees, 7d hold: large +1.5% (t 1.1), **mid +4.0% (t 3.5)**, small +1.2%
   (t 1.3). Baseline long of any mid coin over 7d = +1.7%, so the
   difference is ~+2.3%. Excess return for LOW p99 mid is +2.8% (t 2.4).
   It is positive in 2020, 2021, 2023 and 2024Q1, flat in 2022; median
   trade +1.3%; 187 distinct symbols. Part of the gain is the negative
   funding itself (longs get paid while shorts are crowded).
   - Not stronger in small caps: small is weaker (+1.2%), so "smaller =
     better" does not hold here; the sweet spot is the second tier.
3. **Delta-neutral carry looks viable on paper, for every tier.** When the
   trailing 3d average funding > 0.03%/8h, the next 7d of funding pays a
   median 0.9-1.0% (above the 0.4% four-leg fee in 83-85% of cases, negative
   in only 2-3%); over 30d it pays 3.6-4.9% on average. Funding persists.
   Unmodelled: spot availability (many small perps have no Binance spot),
   slippage, basis at entry/exit, and short-leg margin — the perp price rose
   more than 50% within the week in 5% of large/small cases (67% for mid),
   so the short leg needs ample margin or it gets liquidated while the spot
   leg is fine.
4. Always-on BTC/ETH carry: 17-38%/yr in 2020-2021 and 2024Q1 but ~0-8% in
   2022-2023 — regime dependent, as expected.

## Hypotheses worth a real backtest (pre-register before running)

- **H1 — mid-cap negative-funding long.** Long a rank 21-60 perp when its
  funding is below its own trailing 90d 5th percentile and negative; hold
  7d (fixed); equal weight, max N positions; 0.1%/side + slippage. IS
  2020-2024-03, OOS 2024-04 on. Risk: it is mostly beta in bull years
  (2022 = flat), so compare with the baseline long, not just with BTC.
- **H2 — funding-filtered delta-neutral carry.** Spot long + perp short
  in coins with Binance spot, entered when trailing 3d avg funding >
  0.03%/8h, exited when it turns negative (or after 30d), 2x margin on the
  short leg. Needs spot klines (basis) and spot availability per date
  before it can be backtested honestly.
