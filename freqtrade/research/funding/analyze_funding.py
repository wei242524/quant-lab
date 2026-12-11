"""Exploratory observation: does extreme funding predict forward returns?

This is NOT a strategy backtest. It measures conditional averages on the
in-sample window only (panel built from data up to 2024-03), so later
backtests on 2024-04 onward stay clean.

Definitions (all point-in-time, no look-ahead):
    t          8h boundary (00/08/16 UTC); entry price = perp open at t
    funding_t  funding settled in (t-8h, t], already known at t
    alive      bar starting at t has quote volume > 0 (delisted perps keep
               printing flat zero-volume bars, which are excluded)
    tier       rank by trailing 30d quote volume among alive symbols at t:
               large = top 20, mid = 21-60, small = 61+
    own pct    share of the symbol's previous 270 settlements (90d) that are
               strictly below (HIGH) / strictly above (LOW) funding_t
    fwd ret    simple return open[t+h] / open[t] - 1 (what an equal-notional
               trade earns); after delisting the flat last price is used,
               so delisting losses are kept
    excess     fwd ret minus the equal-weight mean fwd ret of alive symbols
    carry      funding a perp short would receive over (t, t+h]

Usage:
    python analyze_funding.py --panel panel.parquet --out results.md
"""
import argparse

import numpy as np
import pandas as pd
from numpy.lib.stride_tricks import sliding_window_view

HORIZONS = {"8h": 1, "1d": 3, "3d": 9, "7d": 21}
LOOKBACK = 270
MIN_HIST = 90


def own_pct(f):
    """Return (frac_below, frac_above) of each value vs its trailing window."""
    n, m = f.shape
    below = np.full((n, m), np.nan)
    above = np.full((n, m), np.nan)
    pad = np.full((LOOKBACK, m), np.nan)
    x = np.vstack([pad, f])
    win = sliding_window_view(x[:-1], LOOKBACK, axis=0)  # (n, m, LOOKBACK)
    cur = f[:, :, None]
    valid = ~np.isnan(win)
    cnt = valid.sum(axis=2)
    with np.errstate(invalid="ignore"):
        b = (win < cur).sum(axis=2) / cnt
        a = (win > cur).sum(axis=2) / cnt
    ok = (cnt >= MIN_HIST) & ~np.isnan(f)
    below[ok] = b[ok]
    above[ok] = a[ok]
    return below, above


def nw_tstat(x, lag):
    """Newey-West t-stat of the mean of a time series."""
    x = np.asarray(x, float)
    x = x[~np.isnan(x)]
    n = len(x)
    if n < 10:
        return np.nan
    e = x - x.mean()
    s = e @ e / n
    for k in range(1, min(lag, n - 1) + 1):
        s += 2 * (1 - k / (lag + 1)) * (e[k:] @ e[:-k]) / n
    return x.mean() / np.sqrt(s / n) if s > 0 else np.nan


def summarize(mask, val, lag):
    """Average per timestamp first, then stats across timestamps."""
    v = val.where(mask)
    per_t = v.mean(axis=1).dropna()
    n_ev = int(mask.sum().sum())
    return n_ev, len(per_t), per_t.mean(), nw_tstat(per_t.values, lag)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--panel", required=True)
    ap.add_argument("--out", required=True)
    args = ap.parse_args()

    p = pd.read_parquet(args.panel)
    op = p.pivot(index="t", columns="symbol", values="open").sort_index()
    qv = p.pivot(index="t", columns="symbol", values="qvol").reindex_like(op)
    fu = p.pivot(index="t", columns="symbol", values="funding").reindex_like(op)
    full = pd.date_range(op.index[0], op.index[-1], freq="8h")
    op, qv, fu = (d.reindex(full) for d in (op, qv, fu))

    alive = qv > 0
    fu_alive = fu.where(alive)
    vol30 = qv.where(alive).rolling(90, min_periods=60).sum()
    rank = vol30.rank(axis=1, ascending=False)
    tiers = {
        "large": rank <= 20,
        "mid": (rank > 20) & (rank <= 60),
        "small": rank > 60,
    }
    tiers["all"] = rank.notna()

    below, above = own_pct(fu_alive.values)
    below = pd.DataFrame(below, index=op.index, columns=op.columns)
    above = pd.DataFrame(above, index=op.index, columns=op.columns)

    fwd, exc, carry = {}, {}, {}
    for name, h in HORIZONS.items():
        r = op.shift(-h) / op - 1
        fwd[name] = r
        exc[name] = r.sub(r.where(alive).mean(axis=1), axis=0)
        # funding settled in (t, t+h] is booked at t+1 .. t+h
        carry[name] = sum(fu.fillna(0).shift(-k) for k in range(1, h + 1))

    lines = []
    w = lines.append
    w("# Funding-rate observation results (in-sample 2020-01..2024-03)\n")
    w(f"Symbols: {op.shape[1]}, 8h bars: {op.shape[0]}\n")

    base = rank.notna() & alive

    # ---- 1. Own-history extremes ----
    sigs = {
        "HIGH p99": (below >= 0.99) & (fu > 0),
        "HIGH p95": (below >= 0.95) & (fu > 0),
        "LOW p95": (above >= 0.95) & (fu < 0),
        "LOW p99": (above >= 0.99) & (fu < 0),
        "normal": (below < 0.95) & (above < 0.95),
    }
    for kind, data in (("excess (vs cross-section mean)", exc), ("raw", fwd)):
        w(f"\n## 1. Own-history extreme funding -> forward {kind} return, bps\n")
        w("Cell = mean bps [NW t-stat] ; events / distinct timestamps in first column.\n")
        w("| signal | tier | events/ts | " + " | ".join(HORIZONS) + " |")
        w("|---|---|---|" + "---|" * len(HORIZONS))
        for s, m in sigs.items():
            for tn in ("large", "mid", "small", "all"):
                mask = m & tiers[tn] & base
                cells, ne, nt = [], 0, 0
                for hn, h in HORIZONS.items():
                    ne, nt, mu, t = summarize(mask, data[hn], h)
                    cells.append(f"{mu*1e4:+.0f} [{t:+.1f}]")
                w(f"| {s} | {tn} | {ne}/{nt} | " + " | ".join(cells) + " |")

    # ---- 2. Absolute funding level buckets ----
    edges = [-np.inf, -0.001, -0.0003, -1e-9, 0.000101, 0.0003, 0.001, np.inf]
    labels = ["<-0.10%", "-0.10..-0.03%", "-0.03..0%", "0..0.01%",
              "0.01..0.03%", "0.03..0.10%", ">0.10%"]
    w("\n## 2. Absolute funding level (per 8h) -> forward excess return, bps\n")
    w("| level | tier | events | " + " | ".join(HORIZONS) + " | carry 7d bps |")
    w("|---|---|---|" + "---|" * len(HORIZONS) + "---|")
    for i, lab in enumerate(labels):
        lvl = (fu > edges[i]) & (fu <= edges[i + 1])
        for tn in ("large", "mid", "small"):
            mask = lvl & tiers[tn] & base
            cells = []
            for hn, h in HORIZONS.items():
                ne, nt, mu, t = summarize(mask, exc[hn], h)
                cells.append(f"{mu*1e4:+.0f} [{t:+.1f}]")
            _, _, cmu, _ = summarize(mask, carry["7d"], 21)
            w(f"| {lab} | {tn} | {ne} | " + " | ".join(cells) + f" | {cmu*1e4:+.0f} |")

    # ---- 3. Stability by year for the main extremes ----
    w("\n## 3. Stability by year: 3d excess return, bps [t]\n")
    years = sorted(set(op.index.year))
    w("| signal | tier | " + " | ".join(str(y) for y in years) + " |")
    w("|---|---|" + "---|" * len(years))
    for s in ("HIGH p95", "LOW p95"):
        for tn in ("large", "mid", "small"):
            cells = []
            for y in years:
                ym = pd.Series(op.index.year == y, index=op.index)
                mask = sigs[s] & tiers[tn] & base
                mask = mask.mul(ym, axis=0).astype(bool)
                ne, nt, mu, t = summarize(mask, exc["3d"], 9)
                cells.append(f"{mu*1e4:+.0f} [{t:+.1f}] n={ne}")
            w(f"| {s} | {tn} | " + " | ".join(cells) + " |")

    # ---- 4. Trade-level view incl. funding paid/received ----
    w("\n## 4. Contrarian trade P&L incl. funding, before fees, bps\n")
    w("Short after HIGH (receives funding), long after LOW (receives |funding| "
      "when funding stays negative). Gross of fees; round trip fees ~20 bps "
      "at 0.1%/side, plus slippage.\n")
    w("| trade | tier | " + " | ".join(HORIZONS) + " |")
    w("|---|---|" + "---|" * len(HORIZONS))
    for s, sign in (("HIGH p95", -1), ("LOW p95", +1)):
        for tn in ("large", "mid", "small"):
            mask = sigs[s] & tiers[tn] & base
            cells = []
            for hn, h in HORIZONS.items():
                pnl = sign * fwd[hn] - sign * carry[hn]
                ne, nt, mu, t = summarize(mask, pnl, h)
                cells.append(f"{mu*1e4:+.0f} [{t:+.1f}]")
            w(f"| {'short' if sign < 0 else 'long'} after {s} | {tn} | " + " | ".join(cells) + " |")

    w("\nSame trades, 7d hold: by year (mean bps [t] n), median trade, distinct symbols\n")
    w("| trade | tier | " + " | ".join(str(y) for y in years) + " | median | symbols |")
    w("|---|---|" + "---|" * len(years) + "---|---|")
    for s, sign in (("HIGH p95", -1), ("LOW p95", +1)):
        for tn in ("large", "mid", "small"):
            mask = sigs[s] & tiers[tn] & base
            pnl = sign * fwd["7d"] - sign * carry["7d"]
            cells = []
            for y in years:
                ym = pd.Series(op.index.year == y, index=op.index)
                my = mask.mul(ym, axis=0).astype(bool)
                ne, nt, mu, t = summarize(my, pnl, 21)
                cells.append(f"{mu*1e4:+.0f} [{t:+.1f}] n={ne}")
            ev = pnl.where(mask).stack().dropna()
            nsym = int(mask.any(axis=0).sum())
            w(f"| {'short' if sign < 0 else 'long'} after {s} | {tn} | " + " | ".join(cells)
              + f" | {ev.median()*1e4:+.0f} | {nsym} |")

    # ---- 5. Delta-neutral carry: does high funding persist? ----
    w("\n## 5. Delta-neutral carry (spot long + perp short)\n")
    w("Entry when trailing 3d (9 settlements) average funding > threshold. "
      "Income = funding received over the hold. Cost = 4 legs x 0.1% = 40 bps "
      "(no slippage, no spot borrow, basis change ignored). "
      "'p95 run-up' = 95th pct of the max perp price rise during the hold "
      "(margin needed on the short leg).\n")
    avg3 = fu_alive.rolling(9, min_periods=9).mean()
    holds = {"7d": 21, "30d": 90}
    for hn, h in holds.items():
        if hn not in carry:
            carry[hn] = sum(fu.fillna(0).shift(-k) for k in range(1, h + 1))
    runup = {}
    for hn, h in holds.items():
        mx = op[::-1].rolling(h, min_periods=1).max()[::-1].shift(-1)
        runup[hn] = mx / op - 1
    w("| avg3d funding > | tier | events | median carry 7d | mean carry 7d | "
      "share 7d > 40bps | share 7d < 0 | mean carry 30d | share 30d > 40bps | p95 run-up 7d |")
    w("|---|---|---|---|---|---|---|---|---|---|")
    for thr in (0.0001, 0.0003, 0.0005, 0.001):
        for tn in ("large", "mid", "small"):
            mask = (avg3 > thr) & tiers[tn] & base
            c7 = carry["7d"].where(mask).stack().dropna()
            c30 = carry["30d"].where(mask).stack().dropna()
            ru = runup["7d"].where(mask).stack().dropna()
            if len(c7) == 0:
                continue
            w(f"| {thr*100:.2f}% | {tn} | {len(c7)} | {c7.median()*1e4:.0f} | "
              f"{c7.mean()*1e4:.0f} | {(c7 > 0.004).mean():.0%} | {(c7 < 0).mean():.0%} | "
              f"{c30.mean()*1e4:.0f} | {(c30 > 0.004).mean():.0%} | {ru.quantile(.95):.0%} |")

    # ---- 6. Always-on carry for the largest names ----
    w("\n## 6. Always-on perp-short carry, annualized funding by year (%)\n")
    w("| symbol | " + " | ".join(str(y) for y in years) + " |")
    w("|---|" + "---|" * len(years))
    for sym in ("BTCUSDT", "ETHUSDT", "SOLUSDT", "BNBUSDT"):
        if sym not in fu:
            continue
        ann = fu[sym].groupby(fu.index.year).mean() * 3 * 365 * 100
        w(f"| {sym} | " + " | ".join(f"{ann.get(y, np.nan):.1f}" for y in years) + " |")

    with open(args.out, "w") as f:
        f.write("\n".join(lines) + "\n")
    print("\n".join(lines))


if __name__ == "__main__":
    main()
