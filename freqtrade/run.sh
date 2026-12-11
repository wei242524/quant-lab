#!/usr/bin/env bash
# Download BTC/USDT 4h candles from Binance, then backtest EmaCross on an
# in-sample period and an out-of-sample period that is never tuned on.
set -euo pipefail
cd "$(dirname "$0")"

IN_SAMPLE="20200101-20240101"
OUT_OF_SAMPLE="20240101-20261201"

freqtrade download-data --config config.json \
    --timerange 20190601- --timeframes 4h

echo "===== IN-SAMPLE ${IN_SAMPLE} ====="
freqtrade backtesting --config config.json --strategy EmaCross \
    --timerange "${IN_SAMPLE}" --export trades --cache none

echo "===== OUT-OF-SAMPLE ${OUT_OF_SAMPLE} ====="
freqtrade backtesting --config config.json --strategy EmaCross \
    --timerange "${OUT_OF_SAMPLE}" --export trades --cache none
