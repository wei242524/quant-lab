"""Download Deribit BTC DVOL (implied volatility index) hourly candles.

Public endpoint, no API key. Writes user_data/data/dvol/BTC_DVOL-1h.feather
with columns date (UTC, candle open time), open, high, low, close.

    python fetch_dvol.py
"""

import json
import time
import urllib.request
from pathlib import Path

import pandas as pd

URL = (
    "https://www.deribit.com/api/v2/public/get_volatility_index_data"
    "?currency=BTC&resolution=3600&start_timestamp={start}&end_timestamp={end}"
)
START_MS = int(pd.Timestamp("2021-01-01", tz="UTC").timestamp() * 1000)
OUT = Path("user_data/data/dvol/BTC_DVOL-1h.feather")


def fetch(start_ms: int, end_ms: int) -> dict:
    with urllib.request.urlopen(URL.format(start=start_ms, end=end_ms), timeout=60) as r:
        return json.load(r)["result"]


def main() -> None:
    rows = []
    end = int(time.time() * 1000)
    while end and end > START_MS:
        res = fetch(START_MS, end)
        rows.extend(res["data"])
        end = res.get("continuation")
        time.sleep(0.2)
    df = pd.DataFrame(rows, columns=["ts", "open", "high", "low", "close"])
    df = df.drop_duplicates("ts").sort_values("ts")
    df["date"] = pd.to_datetime(df["ts"], unit="ms", utc=True)
    df = df[["date", "open", "high", "low", "close"]].reset_index(drop=True)
    OUT.parent.mkdir(parents=True, exist_ok=True)
    df.to_feather(OUT)
    print(f"{len(df)} rows {df.date.min()} -> {df.date.max()}")


if __name__ == "__main__":
    main()
