# Paper trading: BtcTrendVolEnsemble (dry run)

Strategy: `user_data/strategies/BtcTrendVolEnsemble.py`. Config:
`config-btc-trend-vol.json` (Binance spot BTC/USDT, daily candles, dry run,
100 USDT paper wallet, 0.15% cost per side as in POLICY.md, no API keys).
Research and backtest comparison: `research/btc-trend-vol.md`.

## What it does each day

After the daily candle closes (00:00 UTC = 08:00 Taiwan time) the bot:
1. computes three trend sleeves (close above SMA 150 / 200 / 250) and the
   vol scale min(1, 40% / 30-day vol), on completed candles only;
2. target weight = vol scale x sleeves on / 3;
3. buys or sells at market only if the target is 0 (exit), we hold nothing
   and the target is above 0 (entry), or the gap to the current weight is
   10 percentage points or more;
4. appends one row to `user_data/logs/btc_trend_vol_signals.csv`, whether
   it trades or not.

Most days it does nothing. Expect roughly 2-4 orders a month.

## Start (WSL, from the `freqtrade/` folder)

```bash
source .venv-ft/bin/activate
tmux new -s btcbot          # a terminal that survives closing the window
freqtrade trade \
    --config config-btc-trend-vol.json \
    --strategy BtcTrendVolEnsemble \
    --db-url sqlite:///user_data/tradesv3-btc-trend-vol.dryrun.sqlite \
    --logfile user_data/logs/btc-trend-vol.log
```

Detach from tmux with `Ctrl-b` then `d` (the bot keeps running).
Re-attach later with `tmux attach -t btcbot`. Install tmux once with
`sudo apt install tmux` if it is missing.

## Stop

Attach (`tmux attach -t btcbot`) and press `Ctrl-c` once; wait for
"Bot stopped". Open paper positions stay in the sqlite file and are picked
up on the next start.

## Where things are

| What | Where |
|---|---|
| Bot log | `user_data/logs/btc-trend-vol.log` |
| Daily signal log | `user_data/logs/btc_trend_vol_signals.csv` |
| Paper trades / positions | `user_data/tradesv3-btc-trend-vol.dryrun.sqlite` |

Quick look at paper trades: `freqtrade show-trades --db-url sqlite:///user_data/tradesv3-btc-trend-vol.dryrun.sqlite`.

## Keeping it running

- WSL only runs while Windows is awake. Set Windows power settings so the
  PC does not sleep, and leave the Windows Terminal tab with WSL open
  (the tmux session lives inside that WSL instance).
- Missing a day is not dangerous: when the bot starts again it uses the
  latest completed candle, so a trade is only delayed, not lost. The
  signal log will simply have no row for the days it was off.

## Daily check (reconciliation)

Once a week (or any day), from the `freqtrade/` folder:

```bash
python research/btc_trend_vol/reconcile.py --log user_data/logs/btc_trend_vol_signals.csv
```

It downloads BTCUSDT daily candles from the Binance public archive (a
different path from the bot's live feed), recomputes every sleeve and the
target with the research code, and prints one line per day. It ends with
"N days checked, 0 mismatches" when everything agrees (exit code 0). The
newest day may show "no archive data yet" for a few hours after midnight UTC.

## Moving to Bybit later (not now)

The live account is Bybit; paper trading stays on Binance data because the
research and the reconciliation use Binance candles. Before going live:
- In a copy of the config: `"exchange": {"name": "bybit", ...}`, keep
  `BTC/USDT` spot, set `dry_run: false`, and set the wallet size you
  really want to use (`tradable_balance_ratio` / `dry_run_wallet` no longer
  apply the same way).
- API keys go in a separate, git-ignored file (for example
  `config-private.json` passed as a second `--config`) or in environment
  variables; never in the committed config. Key permissions: spot trading
  only, no withdrawals, IP whitelist if possible.
- Bybit daily candles differ slightly from Binance, so the reconcile script
  may show small target differences; trend flags should still match.
- Run one or two weeks in dry run on Bybit first (same config with
  `dry_run: true`) to check order minimums and fees for your account.
