"""Run a Freqtrade command without loading markets from the exchange.

Freqtrade normally asks the exchange API for market metadata, so pairs that
were delisted (BTG, PPT, STRAT, ...) are dropped from a backtest. This wrapper
builds generic spot market entries for every whitelisted pair instead.
Use it only for backtesting with local data.

    python backtest_offline.py backtesting --config config-rotation.json ...
"""

import sys

from freqtrade.exchange import exchange as exchange_module


def _market(pair: str) -> dict:
    base, quote = pair.split("/")
    return {
        "id": base + quote, "symbol": pair, "base": base, "quote": quote,
        "active": True, "spot": True, "type": "spot", "swap": False,
        "future": False, "option": False, "linear": None, "inverse": None,
        "contract": False, "contractSize": None,
        "precision": {"amount": 1e-8, "price": 1e-10, "base": 1e-8, "quote": 1e-8},
        "limits": {
            "amount": {"min": 1e-8, "max": 1e12},
            "cost": {"min": 1, "max": None},
            "price": {"min": 1e-10, "max": 1e7},
            "leverage": {"min": None, "max": None},
        },
        "info": {}, "taker": 0.001, "maker": 0.001,
    }


def _offline_reload_markets(self, force=False, *, load_leverage_tiers=True):
    markets = {p: _market(p) for p in self._config["exchange"]["pair_whitelist"]}
    self._markets = markets
    self._api.markets = markets
    self._api_async.markets = markets
    self._last_markets_refresh = 10**12


exchange_module.Exchange.reload_markets = _offline_reload_markets
exchange_module.Exchange.validate_timeframes = lambda self, timeframe: None

if __name__ == "__main__":
    from freqtrade.main import main

    sys.exit(main(sys.argv[1:]))
