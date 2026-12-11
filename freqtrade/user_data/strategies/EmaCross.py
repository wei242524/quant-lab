"""EMA crossover on BTC/USDT, long only.

Enter when the fast EMA crosses above the slow EMA.
Exit when the fast EMA crosses back below the slow EMA.
A wide stop loss guards against crashes; there is no ROI target,
so the crossover alone decides when to sell.
"""

import talib.abstract as ta
from pandas import DataFrame

from freqtrade.strategy import IStrategy, IntParameter


class EmaCross(IStrategy):
    INTERFACE_VERSION = 3

    timeframe = "4h"
    can_short = False

    # Never take profit by ROI; let the exit signal close the trade.
    minimal_roi = {"0": 100}
    stoploss = -0.10

    process_only_new_candles = True
    startup_candle_count = 200

    # Defaults are used in plain backtests; hyperopt may search these ranges.
    fast = IntParameter(5, 50, default=20, space="buy")
    slow = IntParameter(30, 200, default=50, space="buy")

    def populate_indicators(self, dataframe: DataFrame, metadata: dict) -> DataFrame:
        for period in set(self.fast.range) | set(self.slow.range):
            dataframe[f"ema_{period}"] = ta.EMA(dataframe, timeperiod=period)
        return dataframe

    def populate_entry_trend(self, dataframe: DataFrame, metadata: dict) -> DataFrame:
        fast = dataframe[f"ema_{self.fast.value}"]
        slow = dataframe[f"ema_{self.slow.value}"]
        crossed_up = (fast > slow) & (fast.shift(1) <= slow.shift(1))
        dataframe.loc[crossed_up & (dataframe["volume"] > 0), "enter_long"] = 1
        return dataframe

    def populate_exit_trend(self, dataframe: DataFrame, metadata: dict) -> DataFrame:
        fast = dataframe[f"ema_{self.fast.value}"]
        slow = dataframe[f"ema_{self.slow.value}"]
        crossed_down = (fast < slow) & (fast.shift(1) >= slow.shift(1))
        dataframe.loc[crossed_down & (dataframe["volume"] > 0), "exit_long"] = 1
        return dataframe
