"""Robustness grid for BTC trend + vol targeting (information only).

Not tuning: config 1 (SMA 200, vol window 30) stays the live candidate
whatever this shows. Grid SMA {150, 200, 250} x vol window {20, 30, 60},
vol target 40%, 10pp band, 0.15%/side, plus the pre-committed ensemble
(equal thirds of SMA 150/200/250 trend signals, vol window 30).

Usage:
    python robustness.py --raw DIR_WITH_BTCUSDT-1d-CSVS --out robustness.md
"""
import argparse
import os
import sys

import numpy as np
import pandas as pd

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import backtest as bt  # noqa: E402

WINDOWS = {"IS": ("2020-01-01", "2024-01-01"), "OOS": ("2024-01-01", "2026-12-01")}


def target(close, sma, vol_win):
    trend = close > close.rolling(sma, min_periods=sma).mean()
    vol = np.log(close).diff().rolling(vol_win, min_periods=vol_win).std() * np.sqrt(365)
    scale = np.minimum(1.0, bt.VOL_TARGET / vol)
    return trend, scale


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--raw", required=True)
    ap.add_argument("--out", required=True)
    args = ap.parse_args()
    close = bt.load(args.raw)

    rows = {}
    for sma in (150, 200, 250):
        for vw in (20, 30, 60):
            trend, scale = target(close, sma, vw)
            rows[f"SMA {sma} / vol {vw}"] = scale.where(trend, 0.0)
    trends = [target(close, s, 30)[0].astype(float) for s in (150, 200, 250)]
    _, scale30 = target(close, 200, 30)
    rows["ensemble SMA 150/200/250, vol 30"] = scale30 * sum(trends) / 3

    L = ["# BTC trend + vol targeting: robustness grid (information only)\n",
         "Sharpe / return / max DD per window. Config 1 = SMA 200 / vol 30.\n",
         "| variant | IS Sharpe | IS return | IS max DD | IS round trips | "
         "OOS Sharpe | OOS return | OOS max DD | OOS round trips |",
         "|---|---|---|---|---|---|---|---|---|"]
    bh = {}
    for wn, (s, e) in WINDOWS.items():
        s, e = pd.Timestamp(s, tz="UTC"), pd.Timestamp(e, tz="UTC")
        idx = close.loc[s - pd.Timedelta(days=1): e - pd.Timedelta(days=1)].index
        bh[wn] = bt.stats(close.loc[idx] / close.loc[idx[0]])
    for name, tgt in rows.items():
        cells = []
        for wn, (s, e) in WINDOWS.items():
            eq, info = bt.simulate(close, tgt, pd.Timestamp(s, tz="UTC"), pd.Timestamp(e, tz="UTC"))
            r, sh, dd = bt.stats(eq)
            cells += [f"{sh:.2f}", f"{r:+.0%}", f"{dd:.0%}", str(info["exits"])]
        L.append(f"| {name} | " + " | ".join(cells) + " |")
    L.append("| BTC hold | " + " | ".join(
        f"{bh[w][1]:.2f} | {bh[w][0]:+.0%} | {bh[w][2]:.0%} | -" for w in WINDOWS) + " |")
    with open(args.out, "w") as f:
        f.write("\n".join(L) + "\n")
    print("\n".join(L))


if __name__ == "__main__":
    main()
