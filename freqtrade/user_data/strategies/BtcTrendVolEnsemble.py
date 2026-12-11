"""BTC daily trend + volatility targeting, ensemble version (paper trading).

Rules (research: freqtrade/research/btc-trend-vol.md, robustness section):
- Three trend sleeves, one third each: close > SMA(150), SMA(200), SMA(250)
  of daily closes.
- Vol scale = min(1, 0.40 / annualised std of the last 30 daily log returns).
- Target weight = vol scale x (number of sleeves in trend) / 3.
- Long only, no leverage. Trade when the target is 0 and we hold BTC
  (exit), when we hold nothing and the target is above 0 (entry), or when
  |target - current weight| >= 0.10 (rebalance band).

Signals use completed daily candles only: Freqtrade drops the running
candle, and the order is placed at the next candle's open.

In dry-run / live mode every new daily candle appends one row to
user_data/logs/btc_trend_vol_signals.csv so it can be checked with
research/btc_trend_vol/reconcile.py even on days with no trade.
"""

import csv
import logging
import os
from datetime import datetime, timezone

import numpy as np
from pandas import DataFrame

from freqtrade.enums import RunMode
from freqtrade.persistence import Trade
from freqtrade.strategy import IStrategy

logger = logging.getLogger(__name__)

SMAS = (150, 200, 250)
VOL_WINDOW = 30
VOL_TARGET = 0.40
BAND = 0.10
SIGNAL_LOG = os.path.join("user_data", "logs", "btc_trend_vol_signals.csv")


class BtcTrendVolEnsemble(IStrategy):
    INTERFACE_VERSION = 3

    timeframe = "1d"
    can_short = False
    minimal_roi = {"0": 100}      # never exit on ROI
    stoploss = -0.99              # no stop loss; the trend filter exits
    use_exit_signal = True
    exit_profit_only = False
    ignore_roi_if_entry_signal = True
    process_only_new_candles = True
    position_adjustment_enable = True
    max_entry_position_adjustment = -1
    startup_candle_count = max(SMAS) + 10

    # ---------- signals ----------
    def populate_indicators(self, dataframe: DataFrame, metadata: dict) -> DataFrame:
        close = dataframe["close"]
        logret = np.log(close).diff()
        dataframe["vol"] = logret.rolling(VOL_WINDOW, min_periods=VOL_WINDOW).std() * np.sqrt(365)
        dataframe["vol_scale"] = np.minimum(1.0, VOL_TARGET / dataframe["vol"])
        n_on = 0
        for n in SMAS:
            sma = close.rolling(n, min_periods=n).mean()
            dataframe[f"trend_{n}"] = (close > sma).astype(float)
            n_on = n_on + dataframe[f"trend_{n}"]
        dataframe["target"] = (dataframe["vol_scale"] * n_on / len(SMAS)).fillna(0.0)
        if self.dp and self.dp.runmode in (RunMode.DRY_RUN, RunMode.LIVE):
            self._log_signal(dataframe, metadata["pair"])
        return dataframe

    def populate_entry_trend(self, dataframe: DataFrame, metadata: dict) -> DataFrame:
        dataframe.loc[dataframe["target"] > 0, ["enter_long", "enter_tag"]] = (1, "trend_on")
        return dataframe

    def populate_exit_trend(self, dataframe: DataFrame, metadata: dict) -> DataFrame:
        dataframe.loc[dataframe["target"] <= 0, ["exit_long", "exit_tag"]] = (1, "trend_off")
        return dataframe

    # ---------- sizing ----------
    def _last_target(self, pair: str) -> float:
        df, _ = self.dp.get_analyzed_dataframe(pair, self.timeframe)
        if df.empty:
            return 0.0
        return float(df["target"].iloc[-1])

    def custom_stake_amount(self, pair: str, current_time: datetime, current_rate: float,
                            proposed_stake: float, min_stake: float | None, max_stake: float,
                            leverage: float, entry_tag: str | None, side: str,
                            **kwargs) -> float:
        equity = self.wallets.get_free(self.config["stake_currency"])
        stake = self._last_target(pair) * equity
        return min(stake, max_stake)

    def adjust_trade_position(self, trade: Trade, current_time: datetime,
                              current_rate: float, current_profit: float,
                              min_stake: float | None, max_stake: float,
                              current_entry_rate: float, current_exit_rate: float,
                              current_entry_profit: float, current_exit_profit: float,
                              **kwargs):
        if trade.has_open_orders:
            return None
        target = self._last_target(trade.pair)
        if target <= 0:
            return None  # the exit signal closes the whole position
        cash = self.wallets.get_free(self.config["stake_currency"])
        pos_value = trade.amount * current_rate
        equity = cash + pos_value
        weight = pos_value / equity
        if abs(target - weight) < BAND:
            return None
        delta = (target - weight) * equity
        if delta > 0:
            return min(delta, max_stake), "rebalance_up"
        # Freqtrade sells amount = -stake x trade.amount / trade.stake_amount,
        # i.e. a negative stake is measured at the average entry price, not at
        # market. Convert the market-value delta so the sold amount is
        # delta / current_rate.
        return delta * trade.stake_amount / pos_value, "rebalance_down"

    # ---------- reconciliation log ----------
    def _log_signal(self, dataframe: DataFrame, pair: str) -> None:
        last = dataframe.iloc[-1]
        row = {
            "logged_at_utc": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S"),
            "candle_date": last["date"].strftime("%Y-%m-%d"),
            "pair": pair,
            "close": f"{last['close']:.2f}",
            "vol": f"{last['vol']:.6f}",
            "vol_scale": f"{last['vol_scale']:.6f}",
            **{f"trend_{n}": int(last[f"trend_{n}"]) for n in SMAS},
            "target": f"{last['target']:.6f}",
        }
        trades = Trade.get_trades_proxy(is_open=True) if Trade.use_db else []
        cash = self.wallets.get_free(self.config["stake_currency"]) if self.wallets else 0.0
        pos = sum(t.amount for t in trades if t.pair == pair) * float(last["close"])
        row["current_weight"] = f"{pos / (cash + pos):.6f}" if cash + pos > 0 else ""
        new = not os.path.exists(SIGNAL_LOG)
        os.makedirs(os.path.dirname(SIGNAL_LOG), exist_ok=True)
        with open(SIGNAL_LOG, "a", newline="") as f:
            w = csv.DictWriter(f, fieldnames=list(row))
            if new:
                w.writeheader()
            w.writerow(row)
        logger.info("BtcTrendVol signal %s", row)
