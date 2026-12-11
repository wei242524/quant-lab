"""Check the paper bot's daily signal log against the research code.

Reads user_data/logs/btc_trend_vol_signals.csv (written by the
BtcTrendVolEnsemble strategy in dry-run / live), downloads BTCUSDT daily
candles from the Binance public archive (data.binance.vision, an
independent path from the bot's own exchange feed), recomputes each
sleeve and the combined target with the research functions, and prints
one line per candle date. Exit code 1 if any day disagrees.

Usage (from the freqtrade/ folder):
    python research/btc_trend_vol/reconcile.py \
        --log user_data/logs/btc_trend_vol_signals.csv --cache ~/.cache/btc_1d
"""
import argparse
import io
import os
import sys
import urllib.request
import zipfile

import pandas as pd

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import backtest as bt  # noqa: E402
import robustness as rb  # noqa: E402

BASE = "https://data.binance.vision/data/spot"
TOL = 1e-3  # target weight tolerance (price rounding between feeds)


def fetch(url, dest):
    if os.path.exists(dest):
        return True
    try:
        with urllib.request.urlopen(url, timeout=60) as r:
            data = r.read()
    except Exception:
        return False
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        with open(dest, "wb") as f:
            f.write(z.read(z.namelist()[0]))
    return True


def download(cache, first_day, last_day):
    os.makedirs(cache, exist_ok=True)
    for m in pd.period_range(first_day, last_day, freq="M"):
        name = f"BTCUSDT-1d-{m}"
        if fetch(f"{BASE}/monthly/klines/BTCUSDT/1d/{name}.zip",
                 os.path.join(cache, name + ".csv")):
            continue
        # current month: monthly file not published yet, use daily files
        for d in pd.date_range(m.start_time, min(m.end_time, pd.Timestamp(last_day)), freq="D"):
            dn = f"BTCUSDT-1d-{d:%Y-%m-%d}"
            fetch(f"{BASE}/daily/klines/BTCUSDT/1d/{dn}.zip",
                  os.path.join(cache, f"BTCUSDT-1d-{d:%Y-%m}-{d:%d}.csv"))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--log", required=True)
    ap.add_argument("--cache", default=os.path.expanduser("~/.cache/btc_1d"))
    args = ap.parse_args()

    log = pd.read_csv(args.log).drop_duplicates("candle_date", keep="last")
    days = pd.to_datetime(log["candle_date"], utc=True)
    download(args.cache, (days.min() - pd.Timedelta(days=300)).date(), days.max().date())
    close = bt.load_any(args.cache)

    trends = {n: rb.target(close, n, 30)[0] for n in (150, 200, 250)}
    _, scale = rb.target(close, 200, 30)
    target = scale * sum(t.astype(float) for t in trends.values()) / 3

    bad = 0
    print("candle_date | bot target | research target | bot trends | research trends | ok")
    for _, row in log.iterrows():
        d = pd.Timestamp(row["candle_date"], tz="UTC")
        if d not in close.index:
            print(f"{row['candle_date']} | {row['target']} | (no archive data yet) | | | ?")
            continue
        rt = tuple(int(trends[n].loc[d]) for n in (150, 200, 250))
        bt_ = tuple(int(row[f"trend_{n}"]) for n in (150, 200, 250))
        ok = rt == bt_ and abs(float(row["target"]) - float(target.loc[d])) <= TOL
        bad += not ok
        print(f"{row['candle_date']} | {float(row['target']):.4f} | {float(target.loc[d]):.4f} | "
              f"{bt_} | {rt} | {'OK' if ok else 'MISMATCH'}")
    print(f"\n{len(log)} days checked, {bad} mismatches")
    sys.exit(1 if bad else 0)


if __name__ == "__main__":
    main()
