from __future__ import annotations

import numpy as np
import pandas as pd


class SignalEngine:
    """20/50 SMA crossover, long-only.

    Simple reading: weight = 1.0 whenever SMA20 > SMA50, else 0.0.
    Until 50 bars of history exist the 50-day SMA is undefined, so weight = 0.0.
    """

    def __init__(self, fast_window: int = 20, slow_window: int = 50) -> None:
        self.fast_window = int(fast_window)
        self.slow_window = int(slow_window)

    def generate(self, data_map: dict[str, pd.DataFrame]) -> dict[str, pd.Series]:
        weights: dict[str, pd.Series] = {}

        for code, df in data_map.items():
            close = df["close"].astype(float)

            sma_fast = close.rolling(self.fast_window, min_periods=self.fast_window).mean()
            sma_slow = close.rolling(self.slow_window, min_periods=self.slow_window).mean()

            valid = sma_fast.notna() & sma_slow.notna()
            long_signal = valid & (sma_fast > sma_slow)

            w = long_signal.astype(float)
            w = w.where(valid, 0.0)
            w = w.clip(lower=0.0, upper=1.0)
            w = w.fillna(0.0)

            # Guarantee exact index alignment with the input frame.
            w.index = df.index
            weights[code] = w

        return weights
