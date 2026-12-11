"""MomentumRotation with a BTC trend (regime) filter.

Same weekly top-N rotation as MomentumRotation, but positions are only held
while BTC is in an uptrend: BTC daily close above its 200-day SMA.
- Regime check uses the BTC/USDT daily bar that just closed (close and SMA
  both include that bar); the order fills at the next open, so no lookahead.
- Regime off: every position gets an exit signal on that bar (all cash).
- Regime back on: new entries wait for the next weekly decision bar.
- Before 200 BTC bars exist (until about 2018-04-27) the regime counts as off.
"""

import pandas as pd
from pandas import DataFrame

from MomentumRotation import MomentumRotation

REGIME_PAIR = "BTC/USDT"
SMA_DAYS = 200


class MomentumRotationRegime(MomentumRotation):
    _regime_cache: dict = {}

    def _regime_on(self) -> pd.Series:
        if "on" not in self._regime_cache:
            btc = self.dp.get_pair_dataframe(pair=REGIME_PAIR, timeframe=self.timeframe)
            close = btc.set_index("date")["close"].astype(float)
            sma = close.rolling(SMA_DAYS, min_periods=SMA_DAYS).mean()
            self._regime_cache["on"] = (close > sma) & sma.notna()
        return self._regime_cache["on"]

    def populate_indicators(self, dataframe: DataFrame, metadata: dict) -> DataFrame:
        dataframe = super().populate_indicators(dataframe, metadata)
        dataframe["regime_on"] = (
            dataframe["date"].map(self._regime_on()).fillna(False).astype(bool)
        )
        return dataframe

    def populate_entry_trend(self, dataframe: DataFrame, metadata: dict) -> DataFrame:
        cond = (
            dataframe["is_decision"]
            & dataframe["in_top"]
            & ~dataframe["delisting"]
            & dataframe["regime_on"]
        )
        dataframe.loc[cond, "enter_long"] = 1
        return dataframe

    def populate_exit_trend(self, dataframe: DataFrame, metadata: dict) -> DataFrame:
        cond = (
            (dataframe["is_decision"] & ~dataframe["in_top"])
            | dataframe["delisting"]
            | ~dataframe["regime_on"]
        )
        dataframe.loc[cond, "exit_long"] = 1
        return dataframe
