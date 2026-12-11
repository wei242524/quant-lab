"""BTC daily trend + volatility targeting (config 1).

Rules are pre-registered in ../btc-trend-vol.md.

Usage:
    python backtest.py --raw DIR_WITH_BTCUSDT-1d-CSVS --start 2020-01-01 \
        --end 2024-01-01 --out results.md
"""
import argparse
import glob
import os

import numpy as np
import pandas as pd

SMA = 200
VOL_WIN = 30
VOL_TARGET = 0.40
BAND = 0.10
COST = 0.0015  # large tier, POLICY.md


def load(raw):
    """Load BTCUSDT daily closes; fails if any day is missing."""
    s = load_any(raw)
    full = pd.date_range(s.index[0], s.index[-1], freq="1D")
    assert s.index.equals(full), "missing daily candles"
    return s


def load_any(raw):
    """Load BTCUSDT daily closes from archive CSVs (monthly or daily files)."""
    frames = []
    for p in sorted(glob.glob(os.path.join(raw, "BTCUSDT-1d-*.csv"))):
        df = pd.read_csv(p, header=None)
        if not str(df.iloc[0, 0]).isdigit():
            df = df.iloc[1:]
        df = df.iloc[:, [0, 4]].astype({0: "int64", 4: "float64"})
        frames.append(df)
    df = pd.concat(frames)
    df.loc[df[0] > 10**14, 0] //= 1000  # microseconds from 2025
    s = df.drop_duplicates(0).set_index(0)[4].sort_index()
    s.index = pd.to_datetime(s.index, unit="ms", utc=True)
    s.name = "close"
    return s


def targets(close):
    trend = close > close.rolling(SMA, min_periods=SMA).mean()
    vol = np.log(close).diff().rolling(VOL_WIN, min_periods=VOL_WIN).std() * np.sqrt(365)
    return (np.minimum(1.0, VOL_TARGET / vol)).where(trend, 0.0)


def simulate(close, tgt, start, end, drift=False):
    """Close index labels are candle open days; a candle's close is the
    end of that day. Decide on day d's close, hold over day d+1.

    drift=False (config 1 research runs): the weight stays at the last
    target between trades, i.e. an implicit free daily rebalance.
    drift=True: the weight drifts with the price between trades, as it
    does for a real position (and in the Freqtrade version)."""
    c = close.loc[start - pd.Timedelta(days=1): end - pd.Timedelta(days=1)]
    t = tgt.loc[c.index]
    r = c.pct_change().fillna(0.0).values
    eq = np.empty(len(c))
    w, e = 0.0, 1.0
    rebal, entries, exits, turnover = 0, 0, 0, 0.0
    for i in range(len(c)):
        e *= 1 + w * r[i]
        if drift and w > 0:
            w = w * (1 + r[i]) / (1 + w * r[i])
        target = t.iloc[i]
        trade = ((target == 0 and w > 0) or (w == 0 and target > 0)
                 or abs(target - w) >= BAND)
        if trade and target != w:
            e -= COST * abs(target - w) * e
            turnover += abs(target - w)
            entries += w == 0 and target > 0
            exits += target == 0 and w > 0
            rebal += 1
            w = target
        eq[i] = e
    return pd.Series(eq, index=c.index), dict(
        rebalances=rebal, entries=entries, exits=exits, turnover=turnover)


def stats(eq):
    r = eq.pct_change().dropna()
    sh = np.sqrt(365) * r.mean() / r.std()
    dd = (eq / eq.cummax() - 1).min()
    return eq.iloc[-1] / eq.iloc[0] - 1, sh, -dd


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--raw", required=True)
    ap.add_argument("--start", required=True)
    ap.add_argument("--end", required=True)
    ap.add_argument("--out", required=True)
    args = ap.parse_args()
    start = pd.Timestamp(args.start, tz="UTC")
    end = pd.Timestamp(args.end, tz="UTC")

    close = load(args.raw)
    tgt = targets(close)
    eq, info = simulate(close, tgt, start, end)
    bh = close.loc[eq.index] / close.loc[eq.index[0]]
    s_ret, s_sh, s_dd = stats(eq)
    b_ret, b_sh, b_dd = stats(bh)
    ok = s_sh > b_sh and info["exits"] >= 10
    avg_w = tgt.loc[eq.index].mean()

    L = [f"# BTC trend + vol targeting config 1, {args.start} .. {args.end}\n",
         "| | return | Sharpe | max DD |", "|---|---|---|---|",
         f"| strategy | {s_ret:+.1%} | {s_sh:.4f} | {s_dd:.1%} |",
         f"| BTC hold | {b_ret:+.1%} | {b_sh:.4f} | {b_dd:.1%} |",
         "",
         f"Round trips (trend exits): {info['exits']}, entries: {info['entries']}, "
         f"trades incl. rebalances: {info['rebalances']}, total turnover "
         f"{info['turnover']:.1f}x equity, mean target weight {avg_w:.2f}.",
         "",
         f"Screen: {'PASS' if ok else 'FAIL'} (Sharpe > BTC and >= 10 round trips).",
         "", "## Calendar-year return", "", "| | " + " | ".join(
             str(y) for y in sorted(set(eq.index.year))) + " |",
         "|---|" + "---|" * len(set(eq.index.year))]
    for name, s in (("strategy", eq), ("BTC hold", bh)):
        yr = s.groupby(s.index.year).last() / s.groupby(s.index.year).last().shift(1).fillna(1.0) - 1
        L.append(f"| {name} | " + " | ".join(f"{v:+.1%}" for v in yr.values) + " |")
    with open(args.out, "w") as f:
        f.write("\n".join(L) + "\n")
    print("\n".join(L))


if __name__ == "__main__":
    main()
