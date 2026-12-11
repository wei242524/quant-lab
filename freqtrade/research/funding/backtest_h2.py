"""Backtest H2: funding-filtered delta-neutral carry (spot long + perp short).

Rules are pre-registered in ../funding-h2-carry.md (config 1).

Usage:
    python backtest_h2.py --panel panel.parquet --start 2020-01-01 \
        --end 2024-03-31 --out results_h2_is.md
"""
import argparse

import numpy as np
import pandas as pd

SLOTS = 10
LEV = 2.0
LIQ_MOVE = 1 / LEV - 0.02  # perp +48% -> isolated margin gone
ENTRY_AVG3 = 0.0003
MAX_BASIS = 0.02
FEES = {"policy 0.5%/side": 0.005, "0.15%/side": 0.0015}


def load(panel_path):
    p = pd.read_parquet(panel_path)

    def wide(col):
        return p.pivot(index="t", columns="symbol", values=col).sort_index()

    op = wide("open")
    full = pd.date_range(op.index[0], op.index[-1], freq="8h")
    d = {c: wide(c).reindex(index=full, columns=op.columns)
         for c in ("open", "high", "qvol", "funding", "spot_open", "spot_qvol", "spot_mult")}
    alive = (d["qvol"] > 0) & (d["spot_qvol"] > 0)
    fu = d["funding"].where(d["qvol"] > 0)
    avg3 = fu.rolling(9, min_periods=9).mean()
    basis = d["open"] / (d["spot_open"] * d["spot_mult"]) - 1
    return d, alive, fu, avg3, basis


def run(d, alive, fu, avg3, basis, fee, log=None):
    pp = d["open"].ffill().values          # perp price, flat after delisting
    ph = d["high"].values
    sp = d["spot_open"].ffill().values     # spot price, flat after delisting
    f = fu.fillna(0.0).values
    a3 = avg3.values
    ok = (alive & (basis.abs() <= MAX_BASIS)).values
    pq = (d["qvol"] > 0).values
    sq = (d["spot_qvol"] > 0).values
    T, S = pp.shape
    cash = 1.0
    # sym -> dict(qs spot qty, qp perp qty, pe perp entry, m margin, t0, cost,
    #             fund = funding received so far)
    pos = {}
    parts = {"funding": 0.0, "fees": 0.0, "liquidation": 0.0}
    trades, liqs, holds = [], [], []
    eq = np.empty(T)

    def value(s, v, t):
        return v["qs"] * sp[t, s] + v["m"] + v["qp"] * (v["pe"] - pp[t, s])

    def close(s, t, liquidated):
        nonlocal cash
        v = pos.pop(s)
        spot_in = v["qs"] * sp[t, s] * (1 - fee)
        parts["fees"] += v["qs"] * sp[t, s] * fee
        if liquidated:
            perp_in = 0.0
            parts["liquidation"] += v["m"]
        else:
            perp_in = v["m"] + v["qp"] * (v["pe"] - pp[t, s]) - v["qp"] * pp[t, s] * fee
            parts["fees"] += v["qp"] * pp[t, s] * fee
        cash += spot_in + perp_in
        trades.append((spot_in + perp_in + v["fund"]) / v["cost"] - 1)  # incl. funding
        holds.append(t - v["t0"])
        if log is not None:
            log.append((s, v["t0"], t, liquidated))

    for t in range(T):
        # 1. liquidation check on the bar that just ended (t-1)
        if t > 0:
            for s in [s for s, v in pos.items()
                      if v["t0"] <= t - 1 and ph[t - 1, s] >= v["pe"] * (1 + LIQ_MOVE)]:
                liqs.append((s, t))
                close(s, t, liquidated=True)
        # 2. funding settled at t
        for s, v in pos.items():
            rec = v["qp"] * pp[t, s] * f[t, s]
            cash += rec
            v["fund"] += rec
            parts["funding"] += rec
        # 3. signal / delisting exits
        for s in [s for s in pos if (a3[t, s] < 0) or not pq[t, s] or not sq[t, s]]:
            close(s, t, liquidated=False)
        equity = cash + sum(value(s, v, t) for s, v in pos.items())
        # 4. entries
        cand = [s for s in np.flatnonzero(ok[t] & (a3[t] > ENTRY_AVG3)) if s not in pos]
        cand.sort(key=lambda s: -a3[t, s])
        for s in cand[: SLOTS - len(pos)]:
            c = min(equity / SLOTS, cash)
            if c <= 0:
                break
            n = c / (1 + 1 / LEV + 2 * fee)
            cash -= c
            parts["fees"] += 2 * n * fee
            pos[s] = dict(qs=n / sp[t, s], qp=n / pp[t, s], pe=pp[t, s], m=n / LEV,
                          t0=t, cost=c, fund=0.0)
        eq[t] = cash + sum(value(s, v, t) for s, v in pos.items())
    eq = pd.Series(eq, index=d["open"].index)
    return eq, np.array(trades), liqs, np.array(holds), parts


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
    args = ap.parse_args()

    d, alive, fu, avg3, basis = load(args.panel)
    sl = slice(pd.Timestamp(args.start, tz="UTC"),
               pd.Timestamp(args.end, tz="UTC") + pd.Timedelta(hours=16))
    d = {k: v.loc[sl] for k, v in d.items()}
    alive, fu, avg3, basis = alive.loc[sl], fu.loc[sl], avg3.loc[sl], basis.loc[sl]

    btc = d["open"]["BTCUSDT"]
    btc_d = btc[btc.index.hour == 0]
    b_ret, b_sh, b_dd = stats(btc_d)

    L = []
    w = L.append
    w(f"# H2 config 1 results, {args.start} .. {args.end}\n")
    w(f"BTC buy-and-hold: return {b_ret:+.1%}, Sharpe {b_sh:.2f}, max DD {b_dd:.1%}\n")
    w("| fee | return | CAGR | Sharpe | max DD | trades | median hold (days) | "
      "liquidations | funding | fees | liquidation loss | pass |")
    w("|---|---|---|---|---|---|---|---|---|---|---|---|")
    yearly = {}
    years_n = (btc_d.index[-1] - btc_d.index[0]).days / 365.25
    for fname, fee in FEES.items():
        eq, tr, liqs, holds, parts = run(d, alive, fu, avg3, basis, fee)
        daily = eq[eq.index.hour == 0]
        ret, sh, dd = stats(daily)
        cagr = (1 + ret) ** (1 / years_n) - 1
        ok = (sh > b_sh) and len(tr) >= 10
        w(f"| {fname} | {ret:+.1%} | {cagr:+.1%} | {sh:.2f} | {dd:.1%} | {len(tr)} | "
          f"{np.median(holds) / 3:.1f} | {len(liqs)} | {parts['funding']:+.3f} | "
          f"{-parts['fees']:+.3f} | {-parts['liquidation']:+.3f} | {'PASS' if ok else 'FAIL'} |")
        yearly[fname] = daily.groupby(daily.index.year).agg(lambda x: x.iloc[-1] / x.iloc[0] - 1)
        if liqs:
            names = ", ".join(f"{d['open'].columns[s]} {d['open'].index[t]:%Y-%m-%d}"
                              for s, t in liqs[:20])
            yearly[fname + " liq"] = names
    w("\nfunding / fees / liquidation loss are cumulative cash amounts in units "
      "of starting equity (1.0). Pass/fail is decided at the policy fee.\n")
    yrs = sorted(set(btc_d.index.year))
    w("\n## Calendar-year return\n")
    w("| | " + " | ".join(str(y) for y in yrs) + " |")
    w("|---|" + "---|" * len(yrs))
    for k, yr in yearly.items():
        if k.endswith(" liq"):
            continue
        w(f"| H2 {k} | " + " | ".join(f"{yr.get(y, np.nan):+.1%}" for y in yrs) + " |")
    by = btc_d.groupby(btc_d.index.year).agg(lambda x: x.iloc[-1] / x.iloc[0] - 1)
    w("| BTC hold | " + " | ".join(f"{by.get(y, np.nan):+.1%}" for y in yrs) + " |")
    for k, v in yearly.items():
        if k.endswith(" liq"):
            w(f"\nLiquidations ({k[:-4]}): {v}\n")
    with open(args.out, "w") as fh:
        fh.write("\n".join(L) + "\n")
    print("\n".join(L))


if __name__ == "__main__":
    main()
