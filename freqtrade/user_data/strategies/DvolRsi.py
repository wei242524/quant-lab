"""Buy BTC when implied volatility is high and price is oversold.

Hypothesis: when the market panics (Deribit BTC DVOL above 70) and RSI(14)
is below 30, selling is overdone and price tends to bounce.
Enter: DVOL > 70 and RSI(14) < 30. Exit: RSI(14) > 50, or a 10% stop loss.

DVOL comes from fetch_dvol.py (hourly candles, timestamp = candle open).
Lookahead guard: a 4h candle opening at t closes at t+4h, and Freqtrade acts
on it at the next open. The DVOL value used for it is the close of the hourly
candle opening at t+3h, which is also known at t+4h, so nothing later leaks in.
"""

from pathlib import Path

import pandas as pd
import talib.abstract as ta
from pandas import DataFrame

from freqtrade.strategy import IStrategy

DVOL_FILE = Path(__file__).resolve().parents[1] / "data" / "dvol" / "BTC_DVOL-1h.feather"


class DvolRsi(IStrategy):
    INTERFACE_VERSION = 3

    timeframe = "4h"
    can_short = False

    minimal_roi = {"0": 100}
    stoploss = -0.10

    process_only_new_candles = True
    startup_candle_count = 50

    dvol_threshold = 70
    rsi_entry = 30
    rsi_exit = 50

    def _dvol_4h(self) -> pd.Series:
        if not hasattr(self, "_dvol_cache"):
            dvol = pd.read_feather(DVOL_FILE).set_index("date")["close"]
            # Bin hours t..t+3 into the 4h candle opening at t; take the last close.
            self._dvol_cache = dvol.resample("4h", label="left", closed="left").last()
        return self._dvol_cache

    def populate_indicators(self, dataframe: DataFrame, metadata: dict) -> DataFrame:
        dataframe["rsi"] = ta.RSI(dataframe, timeperiod=14)
        dataframe["dvol"] = dataframe["date"].map(self._dvol_4h())
        return dataframe

    def populate_entry_trend(self, dataframe: DataFrame, metadata: dict) -> DataFrame:
        cond = (
            (dataframe["dvol"] > self.dvol_threshold)
            & (dataframe["rsi"] < self.rsi_entry)
            & (dataframe["volume"] > 0)
        )
        dataframe.loc[cond, "enter_long"] = 1
        return dataframe

    def populate_exit_trend(self, dataframe: DataFrame, metadata: dict) -> DataFrame:
        dataframe.loc[dataframe["rsi"] > self.rsi_exit, "exit_long"] = 1
        return dataframe
