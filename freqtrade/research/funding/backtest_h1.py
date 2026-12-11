"""Backtest H1: mid-cap negative-funding long (config 1).

Rules are pre-registered in ../funding-h1-negative-funding-long.md.
A small event-driven engine on the 8h panel (Freqtrade is not used here
because funding-rate history and delisted perps need the custom panel).

Usage:
    python backtest_h1.py --panel panel.parquet --start 2020-01-01 \
        --end 2024-03-31 --out results_h1_is.md [--seeds 200]
"""
import argparse
import os
import sys

import numpy as np
import pandas as pd

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from analyze_funding import own_pct  # noqa: E402

SLOTS = 10
HOLD = 21  # 8h bars = 7 days
FEES = {"policy 0.5%/side": 0.005, "0.15%/side": 0.0015}


def load(panel_path):
    p = pd.read_parquet(panel_path)
    op = p.pivot(index="t", columns="symbol", values="open").sort_index()
    qv = p.pivot(index="t", columns="symbol", values="qvol").reindex_like(op)
    fu = p.pivot(index="t", columns="symbol", values="funding").reindex_like(op)
    full = pd.date_range(op.index[0], op.index[-1], freq="8h")
    op, qv, fu = (d.reindex(full) for d in (op, qv, fu))
    alive = qv > 0
    vol30 = qv.where(alive).rolling(90, min_periods=60).sum()
    rank = vol30.rank(axis=1, ascending=False)
    mid = (rank > 20) & (rank <= 60) & alive
    fu_alive = fu.where(alive)
    _, above = own_pct(fu_alive.values)
    above = pd.DataFrame(above, index=op.index, columns=op.columns)
    signal = mid & (above >= 0.95) & (fu_alive < 0)
    return op, fu_alive, mid, signal


def run(op, fu, signal, fee, pick=None, rng=None, mid=None, counts=None, log=None):
    """Simulate the slot engine. Returns (daily equity, trades, entry counts).

    pick=None: strategy entries from `signal` (lowest funding first).
    pick='random': at each t, enter counts[t] random symbols from `mid`.
    """
    px = op.ffill().values  # flat last price after a perp disappears
    f = fu.fillna(0.0).values
    sig = signal.values
    midv = mid.values if mid is not None else None
    T, S = px.shape
    cash, pos = 1.0, {}  # sym -> [qty, exit_bar, entry_cost, funding_paid]
    eq = np.empty(T)
    trades, n_entries = [], np.zeros(T, dtype=int)
    for t in range(T):
        # 1. funding settled at t for positions held over (t-8h, t]
        for s, v in pos.items():
            pay = v[0] * px[t, s] * f[t, s]
            cash -= pay
            v[3] += pay
        # 2. exits
        for s in [s for s, v in pos.items() if v[1] == t]:
            q, _, cost, paid = pos.pop(s)
            proceeds = q * px[t, s] * (1 - fee)
            cash += proceeds
            trades.append((proceeds - paid) / cost - 1)
        equity = cash + sum(q * px[t, s] for s, (q, _, _, _) in pos.items())
        # 3. entries
        if t + HOLD < T:
            if pick is None:
                cand = [s for s in np.flatnonzero(sig[t]) if s not in pos]
                cand.sort(key=lambda s: f[t, s])
                k = min(len(cand), SLOTS - len(pos))
                chosen = cand[:k]
            else:
                pool = [s for s in np.flatnonzero(midv[t]) if s not in pos]
                k = min(counts[t], len(pool), SLOTS - len(pos))
                chosen = list(rng.choice(pool, size=k, replace=False)) if k else []
            for s in chosen:
                slot = min(equity / SLOTS, cash)
                if slot <= 0:
                    break
                q = slot / (1 + fee) / px[t, s]
                cash -= slot
                pos[s] = [q, t + HOLD, slot, 0.0]
                if log is not None:
                    log.append((s, t))
                n_entries[t] += 1
        eq[t] = cash + sum(q * px[t, s] for s, (q, _, _, _) in pos.items())
    eq = pd.Series(eq, index=op.index)
    return eq[eq.index.hour == 0], np.array(trades), n_entries


def stats(daily):
    r = daily.pct_change().dropna()
    dd = (daily / daily.cummax() - 1).min()
    sh = np.sqrt(365) * r.mean() / r.std() if r.std() > 0 else np.nan
    return daily.iloc[-1] / daily.iloc[0] - 1, sh, -dd


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--panel", required=True)
    ap.add_argument("--start", required=True)
    ap.add_argument("--end", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--seeds", type=int, default=200)
    args = ap.parse_args()

    op, fu, mid, signal = load(args.panel)
    # Signals need history from before --start, so slice after computing.
    sl = slice(pd.Timestamp(args.start, tz="UTC"),
               pd.Timestamp(args.end, tz="UTC") + pd.Timedelta(hours=16))
    op, fu, mid, signal = op.loc[sl], fu.loc[sl], mid.loc[sl], signal.loc[sl]

    btc = op["BTCUSDT"]
    btc_d = btc[btc.index.hour == 0]
    b_ret, b_sh, b_dd = stats(btc_d)

    L = []
    w = L.append
    w(f"# H1 config 1 results, {args.start} .. {args.end}\n")
    w(f"BTC buy-and-hold: return {b_ret:+.1%}, Sharpe {b_sh:.2f}, max DD {b_dd:.1%}\n")
    w("| fee | return | Sharpe | max DD | trades | win rate | mean trade | "
      "random median return | random median Sharpe | strategy Sharpe pct vs random | pass |")
    w("|---|---|---|---|---|---|---|---|---|---|---|")
    yearly = {}
    for fname, fee in FEES.items():
        daily, tr, counts = run(op, fu, signal, fee)
        ret, sh, dd = stats(daily)
        rs = []
        for seed in range(args.seeds):
            rng = np.random.default_rng(seed)
            d2, _, _ = run(op, fu, signal, fee, pick="random", rng=rng, mid=mid, counts=counts)
            rs.append(stats(d2)[:2])
        rs = np.array(rs)
        pct = (rs[:, 1] < sh).mean()
        ok = (sh > b_sh) and len(tr) >= 10
        w(f"| {fname} | {ret:+.1%} | {sh:.2f} | {dd:.1%} | {len(tr)} | "
          f"{(tr > 0).mean():.0%} | {tr.mean():+.2%} | {np.median(rs[:, 0]):+.1%} | "
          f"{np.median(rs[:, 1]):.2f} | {pct:.0%} | {'PASS' if ok else 'FAIL'} |")
        yr = daily.groupby(daily.index.year).agg(lambda x: x.iloc[-1] / x.iloc[0] - 1)
        yearly[fname] = yr
    w("\nPass/fail is decided at the policy fee (0.5%/side).\n")
    w("\n## Calendar-year return (first to last daily mark in the year)\n")
    yrs = sorted(set(btc_d.index.year))
    w("| | " + " | ".join(str(y) for y in yrs) + " |")
    w("|---|" + "---|" * len(yrs))
    for fname, yr in yearly.items():
        w(f"| H1 {fname} | " + " | ".join(f"{yr.get(y, np.nan):+.1%}" for y in yrs) + " |")
    by = btc_d.groupby(btc_d.index.year).agg(lambda x: x.iloc[-1] / x.iloc[0] - 1)
    w("| BTC hold | " + " | ".join(f"{by.get(y, np.nan):+.1%}" for y in yrs) + " |")
    with open(args.out, "w") as fh:
        fh.write("\n".join(L) + "\n")
    print("\n".join(L))


if __name__ == "__main__":
    main()
