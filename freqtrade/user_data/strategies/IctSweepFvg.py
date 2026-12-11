"""ICT-style liquidity sweep + bullish fair value gap, long only, BTC/USDT 1h.

Rules (config 1, fixed before the first run):
1. Sweep: candle s has low < lowest low of the previous 20 candles (L20) and
   closes back above L20. The sweep low is low[s]. A newer sweep replaces it.
2. FVG: within the 10 candles after s (j = s+1 .. s+10, with j-2 >= s - 1 not
   required), a bullish fair value gap forms: high[j-2] < low[j].
   Only the first FVG after each sweep is used, and low[j] must be above the
   sweep low.
3. Entry: at the close of candle j, place a buy limit at the top of the gap,
   low[j]. If it is not filled within 10 candles (600 minutes) it is cancelled.
4. Stop loss at the sweep low; take profit at 2R, where
   R = entry - sweep low (prices, before fees).
Everything is decided at the close of candle j with data up to j only.
"""

from datetime import datetime

import numpy as np
from pandas import DataFrame

from freqtrade.persistence import Trade
from freqtrade.strategy import IStrategy, stoploss_from_absolute

SWEEP_LOOKBACK = 20
FVG_WINDOW = 10
REWARD_R = 2.0


def _parse_tag(tag: str) -> tuple[float, float]:
    parts = dict(p.split("=") for p in tag.split(";"))
    return float(parts["entry"]), float(parts["sl"])


class IctSweepFvg(IStrategy):
    INTERFACE_VERSION = 3

    timeframe = "1h"
    can_short = False

    minimal_roi = {"0": 100}
    stoploss = -0.5  # hard cap only; the real stop is the sweep low
    use_custom_stoploss = True
    use_custom_roi = True
    use_exit_signal = False

    process_only_new_candles = True
    startup_candle_count = SWEEP_LOOKBACK + 2

    def populate_indicators(self, dataframe: DataFrame, metadata: dict) -> DataFrame:
        low = dataframe["low"].to_numpy()
        high = dataframe["high"].to_numpy()
        close = dataframe["close"].to_numpy()
        n = len(dataframe)
        l20 = dataframe["low"].shift(1).rolling(SWEEP_LOOKBACK).min().to_numpy()

        signal = np.zeros(n, dtype=bool)
        entry = np.full(n, np.nan)
        sl = np.full(n, np.nan)

        sweep_idx = -1
        sweep_low = np.nan
        used = True
        for j in range(n):
            if not np.isnan(l20[j]) and low[j] < l20[j] and close[j] > l20[j]:
                sweep_idx, sweep_low, used = j, low[j], False
                continue
            if used or sweep_idx < 0 or j - sweep_idx > FVG_WINDOW or j < 2:
                continue
            if high[j - 2] < low[j] and low[j] > sweep_low:
                signal[j] = True
                entry[j] = low[j]
                sl[j] = sweep_low
                used = True

        dataframe["setup"] = signal
        dataframe["limit_price"] = entry
        dataframe["sweep_low"] = sl
        return dataframe

    def populate_entry_trend(self, dataframe: DataFrame, metadata: dict) -> DataFrame:
        rows = dataframe["setup"]
        dataframe.loc[rows, "enter_long"] = 1
        dataframe.loc[rows, "enter_tag"] = [
            f"entry={e:.8f};sl={s:.8f}"
            for e, s in zip(dataframe.loc[rows, "limit_price"], dataframe.loc[rows, "sweep_low"])
        ]
        return dataframe

    def populate_exit_trend(self, dataframe: DataFrame, metadata: dict) -> DataFrame:
        return dataframe

    def custom_entry_price(self, pair: str, trade, current_time: datetime,
                           proposed_rate: float, entry_tag: str | None, side: str,
                           **kwargs) -> float:
        limit, _ = _parse_tag(entry_tag)
        return limit

    def custom_stoploss(self, pair: str, trade: Trade, current_time: datetime,
                        current_rate: float, current_profit: float, after_fill: bool,
                        **kwargs) -> float | None:
        _, sl = _parse_tag(trade.enter_tag)
        return stoploss_from_absolute(sl, current_rate, is_short=False)

    def custom_roi(self, pair: str, trade: Trade, current_time: datetime,
                   trade_duration: int, entry_tag: str | None, side: str,
                   **kwargs) -> float | None:
        _, sl = _parse_tag(trade.enter_tag)
        entry = trade.open_rate
        target = entry + REWARD_R * (entry - sl)
        # ROI is net of fees; convert the price target into a net profit ratio.
        fee_open = trade.fee_open or 0.0
        fee_close = trade.fee_close or 0.0
        return (target * (1 - fee_close)) / (entry * (1 + fee_open)) - 1
