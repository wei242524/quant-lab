# H2: funding-filtered delta-neutral carry (spot long + perp short) — config 1 of 3

Pre-registered 2026-12-11 before any run. Idea from
[funding-rate-observation.md](funding-rate-observation.md) section 5: when
funding has been high for 3 days it tends to stay high, so a hedged
position that collects it should beat its four-leg cost.

## Rules (config 1)

- Data: Binance USD-M `*USDT` perps (delisted included) and the matching
  Binance spot `*USDT` pair, 8h bars (`funding/build_panel.py`, spot from
  `fetch_funding.py --spot`). 1000-prefixed perps map to the unprefixed spot
  pair. Decisions on 8h boundaries (00/08/16 UTC), fills at the 8h open of
  each leg (spot open for spot, perp open for perp), so the spot-perp basis
  at entry and exit is in the result.
- Universe at t: perp and spot both have quote volume > 0 in the bar, and
  |perp / (spot x multiplier) - 1| <= 2% at entry (data-hygiene guard
  against wrong ticker mappings; a real trader would not enter a 2% basis
  either).
- Signal: avg3 = mean of the last 9 settlements (3 days) of funding known
  at t. Entry when avg3 > 0.03% per 8h and the symbol is not held.
- Exit: at the first t where avg3 < 0 (3-day average, not a single
  settlement, so one noisy print does not churn the position). Also exit
  when either leg stops trading (delisting) at its last price, or on
  liquidation (below). No time limit.
- Sizing: 10 slots. A new position uses 1/10 of current mark-to-market
  equity as capital C, split into spot notional N, perp short notional N
  and perp margin N/2 (2x isolated), plus entry fees:
  C = N x (1 + 1/2 + 2 x fee). More signals than free slots: highest
  avg3 first.
- Funding: the perp short receives funding x perp notional (qty x perp
  price) at every settlement while held; pays when funding is negative.
- Liquidation (2x isolated, no top-up): if the perp high of any held bar
  reaches entry perp price x 1.48 (50% margin minus a 2% maintenance
  buffer), the perp margin is lost in full and the spot leg is sold at the
  next 8h open. Every such case is counted and reported.
- Fees: every leg, entry and exit (4 per round trip), at policy 0.5% per
  side (governs pass/fail) and at 0.15% per side (0.1% fee + 0.05%
  slippage). Slippage is inside these rates.
- In-sample 2020-01-01..2024-03-31; out-of-sample 2024-04-01 onward, once,
  only if IS passes.
- Pass rule: Sharpe (sqrt 365, daily mark-to-market) above BTC
  buy-and-hold and at least 10 round trips.
- Reported alongside: P&L split into funding, basis/price, fees and
  liquidation losses; average hold; max drawdown.
