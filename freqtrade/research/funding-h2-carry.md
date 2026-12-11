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

## Results, config 1 in-sample (run 2026-12-11) — PASS (narrowly)

Full output: [funding/results_h2_is.md](funding/results_h2_is.md).
Engine check: all 230 trade returns recomputed independently from spot and
perp prices, funding and fees (match within float tolerance).

| fee | return | CAGR | Sharpe | max DD | trades | median hold | liquidations |
|---|---|---|---|---|---|---|---|
| policy 0.5%/side | +19.3% | +4.2% | 1.17 | 9.6% | 230 | 21 days | 101 |
| 0.15%/side | +44.6% | +9.1% | 2.53 | 4.7% | 230 | 21 days | 101 |
| BTC hold | +868.7% | | 1.14 | 76.7% | | | |

- Passes the rule at the policy fee only by 0.03 Sharpe; return is tiny
  next to BTC. Trades: 2020 86, 2021 80, 2022 3, 2023 52, 2024Q1 9 — it
  only works in bull/high-funding regimes and sits in cash otherwise.
- Liquidations are frequent (101 of 230) because positions are held for
  weeks while alts rally +48%. Since the spot leg rises with the perp, a
  liquidation costs on average ~2% of the slot beyond the mark (lost
  buffer, early exit, extra fees), not the whole margin. A trader who tops
  up margin would avoid most of them; the rules do not allow that.
- Note on the "funding / liquidation loss" columns of the full output:
  liquidation loss is the gross margin forfeited, which is mostly offset
  by the spot leg's gain.


## Results, config 1 out-of-sample 2024-04-01..2026-11-30 (run once) — FAIL

Full output: [funding/results_h2_oos.md](funding/results_h2_oos.md).
Same engine and rules, no change after IS. The IS part of the extended
panel matches the IS panel exactly. All 176 OOS trades recomputed
independently (match).

| fee | return | Sharpe | max DD | trades | median hold | liquidations |
|---|---|---|---|---|---|---|
| policy 0.5%/side | -11.5% | -0.31 | 17.6% | 176 | 4.7 days | 45 |
| 0.15%/side | +1.8% | 0.11 | 15.3% | 176 | 4.7 days | 45 |
| BTC hold | -15.9% | 0.08 | 53.0% | | | |

**Verdict: fails at the policy fee** (Sharpe -0.31 < BTC 0.08). At
0.15%/side it edges BTC (0.11 vs 0.08) but makes +1.8% in 2.7 years, which
is not a strategy worth running.

Why it broke: high-funding episodes after 2024 are short (median hold 4.7
days vs 21 in IS) and mostly in small, newly listed coins, so funding
collected per trade (total +0.12 of equity) is below the four-leg fees
(-0.20 at policy). Liquidations moved to small caps that spiked (HIFI four
times in four days), each followed by re-entry and another set of fees.

Status: config 1 used (IS pass, OOS fail). Configs 2-3 remain on paper,
but any change made now would be shaped by having seen the OOS result, so
the OOS window is no longer clean for this idea. Recommendation: reject.
