Hand-written pipeline test. Run with `python -m lab.screening.run` only
(`screen.py` would redraft it with the LLM because there is no draft_log).

Hold-mode weekly rotation with N=2 over BTC-USDT, ETH-USDT, and ADA-USDT.
On the first bar of each ISO week (union calendar across symbols), rank eligible
symbols by 28-bar close-to-close return and hold the top names at weight 1/N each.
Never resize a held name; exit only when it leaves the top-N list.
