"""DvolRsi config 2: trend filter plus a relative DVOL threshold.

Changes from DvolRsi:
- Enter only when the 4h close is above the 200-day SMA of daily closes.
  The SMA comes from the previous completed UTC day, so it is known before
  any 4h candle of the current day closes.
- DVOL must be above its own trailing 90-day 80th percentile (hourly data,
  window ends at the same hour as the DVOL value) instead of a fixed 70.
  The first 90 days of DVOL history (until about 2021-06-22) give no signal.
Everything else is unchanged: RSI(14) < 30 entry, RSI(14) > 50 exit, 10% stop.
"""

import pandas as pd
import talib.abstract as ta
from pandas import DataFrame

from DvolRsi import DVOL_FILE, DvolRsi

WINDOW_HOURS = 90 * 24


class DvolRsiV2(DvolRsi):
    dvol_quantile = 0.8

    # 200 daily bars = 1200 4h candles before the first signal.
    startup_candle_count = 1210

    def _dvol_4h(self) -> pd.Series:
        if not hasattr(self, "_dvol_cache"):
            dvol = pd.read_feather(DVOL_FILE).set_index("date")["close"]
            q80 = dvol.rolling(WINDOW_HOURS, min_periods=WINDOW_HOURS).quantile(self.dvol_quantile)
            frame = pd.DataFrame({"dvol": dvol, "dvol_q80": q80})
            self._dvol_cache = frame.resample("4h", label="left", closed="left").last()
        return self._dvol_cache

    def populate_indicators(self, dataframe: DataFrame, metadata: dict) -> DataFrame:
        dataframe["rsi"] = ta.RSI(dataframe, timeperiod=14)
        dv = self._dvol_4h()
        dataframe["dvol"] = dataframe["date"].map(dv["dvol"])
        dataframe["dvol_q80"] = dataframe["date"].map(dv["dvol_q80"])

        daily = dataframe.set_index("date")["close"].resample("1D").last()
        sma200 = daily.rolling(200, min_periods=200).mean().shift(1)
        dataframe["sma200_d"] = dataframe["date"].dt.floor("1D").map(sma200)
        return dataframe

    def populate_entry_trend(self, dataframe: DataFrame, metadata: dict) -> DataFrame:
        cond = (
            (dataframe["close"] > dataframe["sma200_d"])
            & (dataframe["dvol"] > dataframe["dvol_q80"])
            & (dataframe["rsi"] < self.rsi_entry)
            & (dataframe["volume"] > 0)
        )
        dataframe.loc[cond, "enter_long"] = 1
        return dataframe


class DvolRsiV3(DvolRsiV2):
    """Config 3: looser entry (RSI(14) < 35, DVOL above its 90-day 70th percentile)."""

    rsi_entry = 35
    dvol_quantile = 0.7
