# Freqtrade workspace

A minimal Freqtrade setup: one strategy (`EmaCross`, 20/50 EMA crossover,
long only, 4h candles, 10% stop loss) on Binance spot BTC/USDT.

## Setup (WSL / Linux, Python 3.11+)

```bash
cd freqtrade
python3 -m venv .venv-ft
source .venv-ft/bin/activate
pip install freqtrade
```

## Run

```bash
./run.sh
```

`run.sh` downloads 4h candles from Binance, then runs two backtests:

| Period | Timerange | Purpose |
|---|---|---|
| In-sample | 2020-01-01 to 2024-01-01 | Develop and tune here |
| Out-of-sample | 2024-01-01 to 2026-12-01 | Check once at the end; never tune on it |

`--cache none` makes every run recompute instead of reusing an older result.

## Config notes

- `dry_run: true`: no real orders, even if you start the bot with `freqtrade trade`.
- Fee 0.1% per side (Binance spot taker without BNB discount).
- Wallet 1000 USDT, one position at a time, all-in.

## Next steps

- Paper trading: `freqtrade trade --config config.json --strategy EmaCross`
  (stays in dry run until `dry_run` is set to false and API keys are added).
- Parameter search: `freqtrade hyperopt --config config.json --strategy EmaCross
  --hyperopt-loss SharpeHyperOptLossDaily --spaces buy --timerange 20200101-20240101 -e 200`
  (in-sample only).
