"""Compare a Freqtrade backtest of BtcTrendVolEnsemble with the research sim.

Rebuilds daily mark-to-market equity from the Freqtrade orders (position x
daily close + cash), computes return / Sharpe / max DD the same way as the
research scripts, and lists trade dates side by side. A research trade on
day d (at the daily close) corresponds to a Freqtrade fill at the open of
d + 1.

Usage:
    python compare_freqtrade.py --raw DIR_WITH_BTCUSDT-1d-CSVS \
        --result user_data/backtest_results/backtest-result-....zip \
        --start 2020-01-01 --end 2024-01-01 --wallet 100000
"""
import argparse
import json
import os
import sys
import zipfile

import numpy as np
import pandas as pd

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import backtest as bt  # noqa: E402
import robustness as rb  # noqa: E402


def freqtrade_orders(path):
    z = zipfile.ZipFile(path)
    name = [n for n in z.namelist() if n.endswith(".json") and not n.endswith("_config.json")][0]
    st = json.loads(z.read(name))["strategy"]["BtcTrendVolEnsemble"]
    fee = st.get("trades", [{}])[0].get("fee_open", 0.0015) if st["trades"] else 0.0015
    rows = []
    for t in st["trades"]:
        for o in t["orders"]:
            sign = 1 if o["ft_is_entry"] else -1
            rows.append(dict(time=pd.Timestamp(o["order_filled_timestamp"], unit="ms", tz="UTC"),
                             qty=sign * o["amount"], cost=o["cost"], tag=o["ft_order_tag"]))
    return pd.DataFrame(rows).sort_values("time"), fee


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--raw", required=True)
    ap.add_argument("--result", required=True)
    ap.add_argument("--start", required=True)
    ap.add_argument("--end", required=True)
    ap.add_argument("--wallet", type=float, default=100000)
    args = ap.parse_args()
    start = pd.Timestamp(args.start, tz="UTC")
    end = pd.Timestamp(args.end, tz="UTC")

    close = bt.load(args.raw)
    orders, fee = freqtrade_orders(args.result)

    # Freqtrade: daily equity at each close, fills happen at the day's open.
    days = close.loc[start - pd.Timedelta(days=1): end - pd.Timedelta(days=1)].index
    cash, qty, eq = args.wallet, 0.0, []
    oi = orders.set_index("time")
    for d in days:
        if d in oi.index:
            for _, o in oi.loc[[d]].iterrows():
                cash -= np.sign(o.qty) * o.cost + o.cost * fee
                qty += o.qty
        eq.append(cash + qty * close.loc[d])
    ft = pd.Series(eq, index=days)

    trends = [rb.target(close, s, 30)[0].astype(float) for s in (150, 200, 250)]
    _, scale = rb.target(close, 200, 30)
    ens = scale * sum(trends) / 3
    res = {}
    for drift in (False, True):
        res[drift] = bt.simulate(close, ens, start, end, drift=drift)
    # Freqtrade's first decision uses the candle of the start day (fill the
    # next day); the research sim also trades on the close before the start.
    res["aligned"] = bt.simulate(close, ens, start + pd.Timedelta(days=1), end, drift=True)

    print(f"## {args.start} .. {args.end}\n")
    print("| version | return | Sharpe | max DD | trades |")
    print("|---|---|---|---|---|")
    for name, (e, info) in (("research, constant weight", res[False]),
                            ("research, drifting weight", res[True]),
                            ("research, drifting weight, same first day as Freqtrade",
                             res["aligned"])):
        r, sh, dd = bt.stats(e)
        print(f"| {name} | {r:+.1%} | {sh:.3f} | {dd:.1%} | {info['rebalances']} |")
    r, sh, dd = bt.stats(ft)
    print(f"| Freqtrade backtest | {r:+.1%} | {sh:.3f} | {dd:.1%} | {len(orders)} |")

    print(f"\nFinal equity ratio Freqtrade / research (aligned) = "
          f"{ft.iloc[-1] / args.wallet / res['aligned'][0].iloc[-1]:.4f}")


if __name__ == "__main__":
    main()
