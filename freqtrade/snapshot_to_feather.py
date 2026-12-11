"""Convert a quant-lab Binance snapshot (frames/*.csv) into Freqtrade feather files.

    python snapshot_to_feather.py \
        ~/.vibe-trading/runs/_snapshots/binance_1d_2017-10-10_2022-12-30 \
        user_data/data_rotation/binance
"""

import sys
from pathlib import Path

import pandas as pd


def main(snapshot_dir: str, out_dir: str) -> None:
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    for csv_path in sorted(Path(snapshot_dir, "frames").glob("*.csv")):
        coin = csv_path.stem.split("-")[0]
        df = pd.read_csv(csv_path)
        df["date"] = pd.to_datetime(df["date"], utc=True)
        df = df[["date", "open", "high", "low", "close", "volume"]]
        df.to_feather(out / f"{coin}_USDT-1d.feather")
        print(f"{coin}/USDT {len(df)} bars")


if __name__ == "__main__":
    main(sys.argv[1], sys.argv[2])
