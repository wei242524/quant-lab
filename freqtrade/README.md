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

## MomentumRotation (top-30 coins, survivorship free)

Port of `lab/strategies/pipeline-rotation` to the full universe: the CMC
2017-12-31 top 30 that traded on Binance (28 coins, delisted ones included).
Every Monday, rank coins by 28-day return and hold the top N
(N = `--max-open-trades`); sell a coin only when it leaves the top N.

```bash
# 1. Build the snapshot with the existing quant-lab tools (from repo root)
python -m lab.research.binance_archive download --from 2017-10 --to 2022-12
PYTHONPATH=agent python -m lab.research.binance_snapshot build

# 2. Convert it for Freqtrade
cd freqtrade
python snapshot_to_feather.py \
    ~/.vibe-trading/runs/_snapshots/binance_1d_2017-10-10_2022-12-30 \
    user_data/data_rotation/binance

# 3. Backtest the screening zone (0.5% fee per side, as in lab/screening/policy.py)
python backtest_offline.py backtesting --config config-rotation.json \
    --datadir user_data/data_rotation/binance --strategy MomentumRotation \
    --timerange 20180101-20221231 --max-open-trades 3 --cache none
```

`backtest_offline.py` is needed because delisted pairs are no longer listed
by the Binance API, and Freqtrade would otherwise drop them.

## DvolRsi (BTC/USDT 4h)

Enter when Deribit BTC DVOL > 70 and RSI(14) < 30; exit when RSI(14) > 50
or at a 10% stop loss. DVOL starts 2021-03-24, so the in-sample period is
2021-04-01 to 2024-04-01 and the out-of-sample period is 2024-04-01 onward.

```bash
python fetch_dvol.py
python backtest_offline.py backtesting --config config.json --strategy DvolRsi \
    --timerange 20210401-20240401 --fee 0.005 --cache none
```

(`backtest_offline.py` is only needed where the Binance API is unreachable;
`freqtrade backtesting ...` works the same otherwise.)
