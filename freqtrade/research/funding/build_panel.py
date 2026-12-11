"""Build an 8h panel (symbol x time) of price, quote volume and funding.

Input: the raw directory written by fetch_funding.py.
Output: a parquet file with one row per (symbol, t) where t is an 8h
boundary (00/08/16 UTC):
    open      perp open price of the 8h bar starting at t
    high      perp high of the 8h bar starting at t
    qvol      quote volume (USDT) of the 8h bar starting at t
    funding   sum of funding rates settled in (t - 8h, t]  (per-8h units;
              symbols with 4h/1h intervals are summed into the 8h window)
    spot_open, spot_qvol   matching Binance spot pair (if raw/spot8h exists);
              for 1000-prefixed perps the spot pair has no prefix, so
              spot_mult = perp price / spot price multiplier (1, 1000, ...)

Usage:
    python build_panel.py --raw /path/to/raw --out panel.parquet
"""
import argparse
import glob
import os

import pandas as pd

from fetch_funding import spot_name

H8 = 8 * 3600 * 1000


def read_klines(path):
    df = pd.read_csv(path, header=None)
    if not str(df.iloc[0, 0]).isdigit():
        df = df.iloc[1:]
    df = df.iloc[:, [0, 1, 2, 7]]
    df.columns = ["t", "open", "high", "qvol"]
    df = df.astype({"t": "int64", "open": "float64", "high": "float64",
                    "qvol": "float64"})
    # Spot archives switched to microsecond timestamps in 2025.
    df.loc[df["t"] > 10**14, "t"] //= 1000
    return df


def read_funding(path):
    df = pd.read_csv(path)
    df = df.rename(columns={"calc_time": "ct", "last_funding_rate": "rate"})
    df = df[["ct", "rate"]].copy()
    df.loc[df["ct"] > 10**14, "ct"] //= 1000
    return df


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--raw", required=True)
    ap.add_argument("--out", required=True)
    args = ap.parse_args()

    kl = {}
    for p in glob.glob(os.path.join(args.raw, "klines8h", "*.csv")):
        sym = os.path.basename(p).split("-8h-")[0]
        kl.setdefault(sym, []).append(read_klines(p))
    fr = {}
    for p in glob.glob(os.path.join(args.raw, "fundingRate", "*.csv")):
        sym = os.path.basename(p).split("-fundingRate-")[0]
        fr.setdefault(sym, []).append(read_funding(p))

    sp = {}
    for p in glob.glob(os.path.join(args.raw, "spot8h", "*.csv")):
        sym = os.path.basename(p).split("-8h-")[0]
        sp.setdefault(sym, []).append(read_klines(p))

    out = []
    for sym in sorted(set(kl) & set(fr)):
        k = pd.concat(kl[sym]).drop_duplicates("t").sort_values("t")
        f = pd.concat(fr[sym]).drop_duplicates("ct").sort_values("ct")
        # A settlement at ct belongs to the 8h window ending at ceil(ct / 8h).
        # Timestamps carry a few ms of jitter, so round to the second first.
        ct = (f["ct"] // 1000) * 1000
        f["t"] = ((ct + H8 - 1) // H8) * H8
        fs = f.groupby("t")["rate"].sum()
        k = k.set_index("t")
        k["funding"] = fs.reindex(k.index)
        k["symbol"] = sym
        sname, mult = spot_name(sym)
        if sname in sp:
            s_ = pd.concat(sp[sname]).drop_duplicates("t").set_index("t")
            k["spot_open"] = s_["open"].reindex(k.index)
            k["spot_qvol"] = s_["qvol"].reindex(k.index)
        else:
            k["spot_open"] = float("nan")
            k["spot_qvol"] = float("nan")
        k["spot_mult"] = mult
        out.append(k.reset_index())
    panel = pd.concat(out, ignore_index=True)
    panel["t"] = pd.to_datetime(panel["t"], unit="ms", utc=True)
    panel.to_parquet(args.out, index=False)
    print(panel.shape, panel["symbol"].nunique(), panel["t"].min(), panel["t"].max())


if __name__ == "__main__":
    main()
