# Fill mechanics (multi-asset weight changes)

Read-only notes from upstream engine source under `agent/backtest/`, plus how
`lab/screening/gate.py` / `lab/screening/run.py` bind them. Every claim cites
`file:line`. Where the source does not settle a question, this document says so
explicitly.

Screening context: the gate accepts only `signal` (price ≈ bar open) and
`end_of_backtest` (price ≈ last bar close for that symbol)
(`lab/screening/policy.py:22`, `lab/screening/gate.py:475-633`).

---

## 1. Fill reasons the engine can produce

All booked fills go through `_record_fill` / `_close_position` with a string
`reason` (`agent/backtest/engines/base.py:2321-2374`, `:2376+`).

| Reason | Trigger |
|--------|---------|
| `signal` | Opening a new position (`_execute_open_order`, `base.py:2255-2264`). Full close or direction flip mid-run (`_close_position(..., "signal")` from hold `_rebalance` at `base.py:1717-1721`, or from rebalance reductions that go to flat at `base.py:2000-2002`). |
| `target_rebalance` | Same-direction **increase** or **partial reduce** under `position_adjustment="rebalance"` only (`base.py:2153-2162`, `:2213-2222`). Documented in `agent/backtest/rebalance_notes.py:131-136`. |
| `end_of_backtest` | Forced terminal close of leftover positions after the bar loop (`base.py:1538-1569`). |
| `liquidation` | Crypto (non–perpetual-strict) wick check: `check_crypto_liquidation` then close (`agent/backtest/engines/crypto.py:644-650`). |
| `position_liquidation` / `account_liquidation` | Perpetual-strict risk path: `_close_position(..., snapshot.status)` (`crypto.py:345-351`). Status values come from the risk model (`agent/backtest/perpetual_risk.py` status typing around the evaluate path; exact enum members are not re-listed here beyond what `crypto.py` passes through). |

Not fill reasons (plan / diagnostics only):

- Opening-plan rejection codes recorded by `_on_plan_rejected`: `no_target_weight`,
  `already_held`, `no_data`, `no_bar`, `execution_blocked`, `invalid_price`,
  `zero_size`, `insufficient_capital` (`base.py:915-938`, planner at `:1748-1788`).
- Of those, only the “wanted but unfillable” subset counts toward
  `unfilled_plan_rejections` (`UNFILLED_PLAN_REASONS` at `base.py:867-873`,
  metrics at `:875-898`).
- Crypto event `insufficient_capital_after_liquidation` rejects an order; it does
  not book a fill (`crypto.py:500-508` area; event reason string at `:505`).

---

## 2. Target-weight changes → which fill reason?

Signals are shifted **one bar on each symbol’s own calendar** before execution
(next-bar-open semantics): `base.py:256-257`, `:350-355`.

Default screening config does **not** set `position_adjustment`, so the engine
default `"hold"` applies (see §3).

### (a) Holding goes `0 → >0` or `>0 → 0`

- **Open:** fill `reason="signal"`, action `open` (`base.py:2255-2264`).
- **Close to flat:** fill `reason="signal"`, action `close` (`base.py:1714-1721`).
- Under `"rebalance"`, a full exit still closes with `"signal"`; only
  same-direction partial resize uses `"target_rebalance"`
  (`base.py:2000-2002`, `rebalance_notes.py:133-136`).

### (b) Non-zero weight → different non-zero weight (same direction)

- **`hold`:** **no fill**. Same-direction resizes are dropped and logged
  (`_record_dropped_target_adjustments`, `base.py:1808-1856`). Hold execution
  only closes on flat or direction change (`base.py:1419-1426`); opens only when
  currently flat (`base.py:1440-1445`).
- **`rebalance`:** if outside the slippage fill-price band (and outside
  `rebalance_tolerance` when that is > 0), books `target_rebalance`
  (`base.py:1925-1970`, `:2135-2222`).

### (c) Weights unchanged, prices drift

- **`hold`:** no fill. Dropped-adjustment logic compares **targets** to the
  previous target, not mark-to-market weight vs target (`base.py:1813-1816`,
  `:1826-1829`).
- **`rebalance`:** may resize if held size vs target-implied size drifts past
  `rebalance_tolerance` and outside the buy/sell slipped-size band; fill reason
  `target_rebalance` (`base.py:1925-1946`). If increase and reduction flags are
  both true or both false (target inside fill-price band), skip (`base.py:1942-1946`).

---

## 3. `position_adjustment` and `rebalance_tolerance`

| Knob | Allowed values | Default | Effect |
|------|----------------|---------|--------|
| `position_adjustment` | `"hold"` or `"rebalance"`; anything else → `ValueError` | `"hold"` | hold = enter once; exit or flip only. rebalance = pin toward target every executable bar (subject to mask/tolerance). | `base.py:561-563`, schema default `agent/backtest/runner.py:99` |
| `rebalance_tolerance` | finite `≥ 0` | `0.0` | Only under rebalance: skip resize if `\|held_size - ref_size\| ≤ tol * \|ref_size\|` with `ref_size` at **unslipped** open (`base.py:577-579`, `:1933-1940`). Comments note a **changed** target still breaches any sane band (`base.py:1931-1932`, `runner.py:106-109`). |
| `rebalance_mask` | optional calendar mask | `None` | Requires `position_adjustment='rebalance'` (`base.py:567-570`). |

**Screening `run.py` does not set either.** `build_config` writes source, codes,
dates, fees, slippage, benchmark only (`lab/screening/run.py:56-69`). Engine /
schema defaults therefore apply: **`hold` + `0.0`**.

---

## 4. Bar and price field vs decision; look-ahead

| Reason | Fill bar | Price field | Look-ahead |
|--------|----------|-------------|------------|
| `signal` (mid-run open/close) | Execution bar = **signal bar + 1** on that symbol’s calendar (`base.py:350-355`) | `execution_open(bar)` → `open`, fallback `close` (`base.py:940-942`), then `_execution_price` / slippage (`base.py:697-703`) | Intended next-open. Fill does not use the decision bar’s close for the trade price. Whether using the next bar’s open is “look-ahead” relative to a close-of-bar decision is a modelling choice; the engine’s documented contract is next-bar-open (`base.py:256-257`). |
| `target_rebalance` | Same execution bar as above | Same: bar **open** (then slippage) | Same as `signal`. |
| `end_of_backtest` | Last executed unified calendar bar (`base.py:1539-1541`) | Mark from close matrix via `_safe_price` (uses unbounded valuation ffill when needed) (`base.py:1546-1552`, `:2568-2595`), then `_execution_price` | Uses **close** of that last bar (after slippage), not open. |
| `liquidation` | Current `on_bar` timestamp | Adverse liquidation mark, then slippage (`crypto.py:644-650`) | Wick-based mark; not the open. |
| perp `*_liquidation` | Risk-eval bar | Mark fields; close path passes mark without `_execution_price` wrapper (`crypto.py:345-351`) | Mark / adverse extrema, not spot open. |

Price-limit base prices are required to be historical (`pre_close` / prior close),
not current close (`base.py:731-737` area — limit-check helpers). That is a
separate path from normal crypto spot opens.

---

## 5. Costs (maker / taker / slippage) by fill reason?

**Slippage:** mid-run `signal`, `target_rebalance`, and `end_of_backtest` all pass
through `_execution_price` → `apply_slippage` (plus optional `extra_slippage_bps`)
(`base.py:697-703`).

Exceptions:

- Crypto `perpetual_strict` **and** `position_adjustment == "rebalance"`:
  `apply_slippage` returns the price unchanged (`crypto.py:156-160`).
- Perp liquidation closes pass mark price into `_close_position` without
  `_execution_price` (`crypto.py:351`).

**Commission:** opens/increases/closes/reduces call `_execution_commission` →
`calc_commission`. Crypto: opens/increases use **taker**; closes/reduces use
**maker**, unless `perpetual_strict` (then always taker)
(`crypto.py:147-154`). Fee schedule is **open vs close**, not fill-reason string.
Thus `target_rebalance` increase pays open/taker fees; partial reduce pays
close/maker fees (non-strict).

Screening sets `maker_rate = taker_rate = fee_per_side` and `slippage = 0.0`
(`lab/screening/policy.py:15-16`, `lab/screening/run.py:64-67`), so with defaults
open and close fee rates match and slipped price equals raw open/close for gate
checks.

---

## 6. Same bar: sells + buys, cash, partials / rejections

### Hold mode (`_execute_bars`)

1. **Closes first** (exit / flip) over `codes` iteration order
   (`base.py:1410-1426`). Comment: avoids rotation depending on symbol order
   (`base.py:1410-1413`).
2. Plan **new opens** (sorted symbols). If sum(cost) > cash, binary-search one
   **common scale**; sleeves that drop out → `_on_plan_rejected(..., "insufficient_capital")`
   (`base.py:1428-1490`).
3. Execute planned opens (`base.py:1492-1493`).

### Rebalance mode

1. Plan reductions and opens/increases.
2. Project cash: `available_cash + projected_reduction_buying_power(reductions) - open costs`;
   scale opens if needed (`base.py:1972-1998`).
3. **Commit all reductions first**, then opens/increases (`base.py:2000-2009`).

Default `projected_reduction_buying_power` sums reduction credits → **same-bar
sales can fund buys** (`base.py:630-638`). Settlement-based markets may override
to zero; crypto/spot default is immediate credit.

### Partials and `unfilled_plan_rejections`

- Not exchange-style partial fills of a single order: a **common scale** plus lot
  rounding; a sleeve that rounds to zero is dropped as `insufficient_capital`
  (`base.py:2011-2030` comments, rejection hook `:1470` narrative in docstring).
- `unfilled_plan_rejections` counts only `UNFILLED_PLAN_REASONS`
  (`base.py:867-873`, `:875-898`).
- If reductions themselves consume cash and nothing fits → atomic `ValueError`
  (`base.py:1980-1985`).

---

## 7. Ragged data across assets

**Unified calendar:** union of all symbols’ indexes (`base.py:271-292`).

### (a) Asset whose data starts later

- No rows before its first trade date. Targets on the unified grid are placed
  from each symbol’s own shifted series; missing cells are ffilled with a
  **bounded** limit then NaN→0 (`base.py:350-362`, ffill limit `:308-310`).
- Opening requires `ts in frame.index`; otherwise plan rejects `no_bar` /
  `_rebalance` returns early (`base.py:1709-1710`, `:1762-1764`).
- **Before its first bar:** effective target weight is 0 (no open). There is no
  separate “pending weight” fill.

### (b) Asset whose data ends early while held

- Mid-run, if `ts not in df.index`, hold `_rebalance` / rebalance loops **skip**
  (no close) (`base.py:1709-1710`, `:1877-1878`).
- Position remains. Valuation uses **unbounded** ffill close (`close_val`) then
  entry fallback (`base.py:321-323`, `:2568-2595`).
- At run end, engine still attempts `_close_position(..., "end_of_backtest")` at
  unified `last_ts` with mark from `_safe_price` on that row
  (`base.py:1538-1569`). That mark may be a **stale** last traded close carried
  forward, not necessarily the symbol’s last native bar’s close.
- **Gate interaction:** screening requires `end_of_backtest` timestamp == that
  **symbol’s last OHLCV bar** and price ≈ that bar’s close
  (`lab/screening/gate.py:591-633`). If unified `last_ts` ≠ the symbol’s last
  bar, or the mark ≠ that close, the trial is **VOID**. The engine does not
  fail the run solely because a sleeve ended early; it force-closes (unless
  `can_liquidate_at_end` blocks — then it retains the position without a fill,
  `base.py:1553-1568`).

### (c) Gap of missing bars for a held asset

- Trading/decision close matrix: ffill limit **5** bars (or **10** if multiple
  markets) (`base.py:308-320`).
- Valuation matrix: unbounded ffill (`base.py:321-323`).
- After the trading ffill limit, targets become 0 via `nan_to_num`, but without a
  real bar the engine **does not execute** the implied close (`base.py:1709-1710`).
- No dedicated fill reason for “gap / stale halt”. Behavior is skip trading +
  mark from valuation ffill / entry fallback.

---

## 8. Rotation strategy vs our gate

### Will VOID under normal multi-asset screening

| Engine outcome | Why |
|----------------|-----|
| `target_rebalance` fills | Not in `accepted_fill_reasons` (`policy.py:22`, `gate.py:484-500`). Requires `position_adjustment=rebalance`. Screening does not set that (`run.py:56-69`), so defaults avoid this **unless** config is changed. |
| `liquidation` / `position_liquidation` / `account_liquidation` | Not accepted (`gate.py:484-500`). |
| `signal` with non-zero slippage | Gate compares to **raw open** (`gate.py:536-557`); engine applies slippage (`base.py:697-703`, `crypto.py:156-160`). Screening default `slippage=0.0` keeps them aligned (`policy.py:16`). |
| `end_of_backtest` for an early-ending held coin when unified last bar ≠ that symbol’s last OHLCV bar, or mark ≠ that close | `gate.py:591-633`. Likely for ragged ends in a 20–30 coin rotation. |
| `end_of_backtest` with `action != "close"` | Rejected (`gate.py:560-578`). |

### Wrongly accepted, or silent (no VOID) risks

- **`signal` at next open is intended and accepted** when price matches open
  (`gate.py:518-557`). Matches engine next-bar-open design with screening
  slippage 0.
- **Hold drops same-direction multi-asset reweights** → **no fill** → gate never
  sees them; portfolio weights may not match the SignalEngine targets
  (`base.py:1808-1856`, metrics note `:1209-1230` area). A weekly rotation that
  only resizes still-held names under `"hold"` will **not** trade those legs.
- Gate does **not** verify the +1 bar shift against the signal series; it only
  checks fill reason and price vs OHLCV.
- Unfilled plans and missing mid-gap closes produce **no fill** → not VOID’d by
  the fill gate (`base.py:875-898`, `:1709-1710`).
- Whether any non-default screening path sets `position_adjustment=rebalance`
  is **not determined** from `run.py` alone (it does not set the field).

### Practical implication for weekly rotation among 20–30 coins

With screening defaults (`hold`):

- Entering / exiting names → `signal` @ next open (gate-OK if open matches).
- Changing weight among already-held names **without** flipping to flat →
  **dropped; no fill**.
- Names that delist / end early while held → terminal `end_of_backtest` may
  **VOID** the gate on timestamp/price mismatch.

To actually resize held weights, the engine requires
`position_adjustment="rebalance"`, which produces `target_rebalance` fills that
**our gate currently rejects**.

---

## Summary table

| Fill reason | Trigger | Bar / price | Cost applied | Look-ahead risk | Source lines |
|-------------|---------|-------------|--------------|-----------------|--------------|
| `signal` | New open; mid-run full close / flip | Exec bar = signal+1; **open** (+ slip) | Open→taker (crypto); close→maker (crypto non-strict); slip via `_execution_price` | No decision-bar close for fill; next-open by design | `base.py:350-355`, `:1717-1721`, `:2255-2264`, `:940-942`, `:697-703`; `crypto.py:147-160` |
| `target_rebalance` | Same-dir increase/partial reduce in rebalance mode | Same exec bar; **open** (+ slip) | Increase like open; reduce like close | Same as `signal` | `base.py:2135-2222`, `:1925-1970`; `rebalance_notes.py:131-136` |
| `end_of_backtest` | Leftover positions after bar loop | Unified last bar; mark≈**close** (val ffill) then slip | Close fees + slip | Uses last close, not open | `base.py:1538-1569`, `:2568-2595` |
| `liquidation` | Crypto wick / liq check | Current bar; adverse mark + slip | Close fees + slip on mark | Wick mark, not open | `crypto.py:644-650` |
| `position_liquidation` / `account_liquidation` | Perp risk snapshot | Risk bar; mark fields (no `_execution_price`) | Close path + extra liq fee | Mark / adverse | `crypto.py:345-351` |

Plan-only (not fills): `no_data`, `no_bar`, `execution_blocked`, `invalid_price`,
`zero_size`, `insufficient_capital` (counted); `no_target_weight`, `already_held`
(not counted) — `base.py:867-873`, `:915-938`.

---

## Gate decisions (2026-12-08)

Strategy definition for screening hold-mode rotation: enter new names with available
cash at a target of 1/N, never resize while held, exit when dropped from the list.
`lab/screening/policy.py` sets `position_adjustment="hold"`; `run.py` always writes
that key into the run `config.json` (engine schema field `position_adjustment`).

The screening gate now enforces three related checks (each failure → VOID; missing
data → VOID):

1. **Config matches policy.** `config.json` `position_adjustment` must equal
   `policy.position_adjustment` (default `"hold"`). Missing key or `"rebalance"` → VOID
   (`POSITION_ADJUSTMENT`).

2. **No dropped same-direction resizes.** `artifacts/metrics.csv`
   `dropped_target_adjustment_count` must be present and equal `0`. A positive count
   means hold mode silently dropped a same-direction weight change → VOID
   (`DROPPED_TARGET_ADJUSTMENTS`). Scorecard also surfaces the flat engine fields
   `dropped_target_adjustments` (from that count) and `unfilled_plan_rejections`
   (shown; not a VOID reason by itself).

3. **end_of_backtest vs early-ending symbols.** `unified_last` is the last timestamp
   of `artifacts/equity.csv`. It must equal the latest last-bar timestamp across the
   run's OHLCV symbols; otherwise VOID. For each `end_of_backtest` fill of symbol `c`
   with `last_c` = `c`'s last OHLCV bar:
   - if `last_c == unified_last`: keep the prior rule (fill timestamp = `last_c`,
     price ≈ close at `last_c`).
   - if `last_c < unified_last`: require fill timestamp = `unified_last` and price ≈
     close at `last_c` (same relative tolerance as other price checks). Scorecard
     `ended_early_closes` counts these early-end closes.
   - anything else → VOID (`FILL_PRICE`).

### Known edge (unverified)

A held coin with a gap longer than the trading forward-fill limit (5 bars) may have
its target go `0 → 1/N` while still held. That might be recorded as a dropped
target adjustment and VOID the trial (fail closed). Confirm from engine source only
if it appears in a real screening run.
