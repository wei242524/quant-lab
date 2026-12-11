"""Weekly top-N momentum rotation (port of lab/strategies/pipeline-rotation).

On the first daily bar of each ISO week, rank every pair in the whitelist by
its 28-bar close-to-close return and hold the top N names.
Hold mode: a held name is never resized and is sold only when it leaves the
top-N list. New names are bought with available cash (max_open_trades = N,
stake_amount = "unlimited", so each new trade gets free cash / free slots).

Fills follow Freqtrade: a signal on bar t fills at the open of bar t+1.
A pair whose data ends early (delisted) gets an exit signal on its
second-to-last bar, so the position closes at the open of its last bar.
"""

import pandas as pd
from pandas import DataFrame

from freqtrade.strategy import IStrategy

LOOKBACK_BARS = 28


class MomentumRotation(IStrategy):
    INTERFACE_VERSION = 3

    timeframe = "1d"
    can_short = False

    minimal_roi = {"0": 100}
    stoploss = -0.99
    use_exit_signal = True
    exit_profit_only = False
    ignore_roi_if_entry_signal = True

    process_only_new_candles = True
    startup_candle_count = LOOKBACK_BARS + 1

    _rank_cache: dict = {}

    def bot_start(self, **kwargs) -> None:
        # N is the number of slots: set it with max_open_trades.
        self.top_n = int(self.config["max_open_trades"])

    def _top_flags(self) -> pd.DataFrame:
        """Boolean frame (date x pair): pair is in the top N on that decision bar."""
        pairs = self.dp.current_whitelist()
        key = (tuple(pairs), self.top_n)
        if key in self._rank_cache:
            return self._rank_cache[key]

        closes = {}
        for pair in pairs:
            df = self.dp.get_pair_dataframe(pair=pair, timeframe=self.timeframe)
            if df is None or df.empty:
                continue
            closes[pair] = df.set_index("date")["close"].astype(float)
        panel = pd.DataFrame(closes).sort_index()

        # 28-bar return per pair on its own bars (needs 29 closes).
        rets = {}
        for pair, s in closes.items():
            s = s.dropna()
            rets[pair] = s / s.shift(LOOKBACK_BARS) - 1.0
        rets = pd.DataFrame(rets).reindex(panel.index)

        iso = panel.index.isocalendar()
        week_key = iso["year"].astype(int) * 100 + iso["week"].astype(int)
        is_decision = ~week_key.duplicated()

        flags = pd.DataFrame(False, index=panel.index, columns=panel.columns)
        for ts in panel.index[is_decision.values]:
            row = rets.loc[ts].dropna()
            # Highest return first; ties broken by pair name ascending.
            ranked = sorted(row.items(), key=lambda kv: (-kv[1], kv[0]))
            for pair, _ in ranked[: self.top_n]:
                flags.at[ts, pair] = True
        decision = pd.Series(is_decision.values, index=panel.index)

        self._rank_cache[key] = (flags, decision, panel.index.max())
        return self._rank_cache[key]

    def populate_indicators(self, dataframe: DataFrame, metadata: dict) -> DataFrame:
        flags, decision, global_end = self._top_flags()
        pair = metadata["pair"]
        dates = dataframe["date"]
        dataframe["is_decision"] = dates.map(decision).fillna(False).astype(bool)
        dataframe["in_top"] = dates.map(flags[pair]).fillna(False).astype(bool)
        # Data ends before the global end: the pair was delisted.
        last_date = dates.max()
        dataframe["delisting"] = (last_date < global_end) & (
            dates == dates.iloc[-2] if len(dates) > 1 else False
        )
        return dataframe

    def populate_entry_trend(self, dataframe: DataFrame, metadata: dict) -> DataFrame:
        cond = dataframe["is_decision"] & dataframe["in_top"] & ~dataframe["delisting"]
        dataframe.loc[cond, "enter_long"] = 1
        return dataframe

    def populate_exit_trend(self, dataframe: DataFrame, metadata: dict) -> DataFrame:
        cond = (dataframe["is_decision"] & ~dataframe["in_top"]) | dataframe["delisting"]
        dataframe.loc[cond, "exit_long"] = 1
        return dataframe
