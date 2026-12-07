# Crypto backtest code map

Read-only map of the **crypto / OKX / daily** path, anchored on a real run:

`~/.vibe-trading/runs/20261207_120418_16_96a210/`

That run used `source=okx`, `codes=["BTC-USDT"]`, `start_date=2017-10-10`,
`end_date=2022-12-31`, `evaluation_start_date=2018-01-01`, `interval=1D`,
`commission=0.005`, `slippage=0.0`, `engine=daily`, `position_adjustment=hold`.

Claims cite file path + symbol. Where the code does not settle a question,
this document says **UNCLEAR** instead of guessing.

---

## 1. End-to-end flow

Concrete path for `vibe-trading run -p "..."` → run directory → backtest artifacts.

### 1.1 CLI → agent loop → run directory

1. Entry point `vibe-trading` → `cli:main` (`pyproject.toml` `[project.scripts]`;
   package under `agent/cli/`).
2. `cli.commands.dispatch` routes `args.command == "run"` to
   `execution._handle_prompt_command` (`agent/cli/commands/dispatch.py` ~101–108).
3. `_handle_prompt_command` resolves `-p` / `--prompt` via `_read_prompt_source`,
   then calls `cmd_run` (`agent/cli/commands/execution.py` ~798–821).
4. `cmd_run` → `_run_agent` builds `AgentRuntime` and runs the turn
   (`agent/cli/commands/execution.py` ~195–215, ~402).
5. `AgentRuntime._prepare_turn` (`agent/src/agent/runtime.py` ~310–435):
   - Ensures runs root via `get_runs_dir()` → `~/.vibe-trading/runs`
     (`agent/src/config/paths.py` `get_runs_dir`, `get_runtime_root`).
   - `RunStateStore.create_run_dir` creates
     `{YYYYMMDD_HHMMSS_mmm}_{6hex}/` plus `code/`, `logs/`, `artifacts/`
     (`agent/src/core/state.py` `create_run_dir` ~16–32). Example:
     `20261207_120418_16_96a210`.
   - Writes `req.json` (`save_request`).
   - Writes `run_manifest.json` (`write_run_manifest` from
     `agent/src/product/artifacts.py`, called at runtime.py ~405).
   - Starts `UsageLedger` → later updates `llm_usage.json`
     (`agent/src/product/usage.py`).
6. Agent loop (skills + tools). For strategy work the
   `strategy-generate` skill (`agent/src/skills/strategy-generate/SKILL.md`)
   instructs writing `config.json` and `code/signal_engine.py` via `write_file`,
   then calling the `backtest` tool. Model provenance for those two paths is
   recorded in `strategy_provenance.json`
   (`agent/src/product/write_targets.py` `record_written_target`).

### 1.2 Backtest tool → engine subprocess

7. Tool `BacktestTool.execute` → `run_backtest(run_dir, roots=...)`
   (`agent/src/tools/backtest_tool.py` ~195–363).
8. Validates `config.json` (`source` ∈ `VALID_SOURCES`) and
   `code/signal_engine.py`, then
   `Runner.execute(agent/backtest/runner.py, run_path, cli_args=[run_path])`
   (`backtest_tool.py` ~243–258; subprocess runner in `agent/src/core/runner.py`).
9. On success/failure: `RunStateStore.mark_success` / `mark_failure` →
   `state.json` (`backtest_tool.py` ~282–286).

### 1.3 `backtest.runner.main` (inside the subprocess)

10. `python -m backtest.runner <run_dir>` → `main(Path)`
    (`agent/backtest/runner.py` `__main__` ~2420–2424, `main` ~1504–1660).
11. Order inside `main`:
    - `safe_run_dir` whitelist check.
    - Load + `BacktestConfigSchema` validate (`runner.py` ~88–286, ~1554–1562).
    - For `engine == "daily"`: `validate_signal_timing` on
      `code/signal_engine.py` (`backtest/signal_timing.py`).
    - AST-safe load of `SignalEngine`; `_validate_signal_engine_class`.
    - `fetch_data_map(config)` → OKX (this run) via registry.
    - Select market engine: okx → `CryptoEngine`
      (`_select_market_engine` ~1941–1943).
    - `CryptoEngine.run_backtest(...)` → `BaseEngine.run_backtest`
      (`engines/crypto.py` `run_backtest` ~127–137; `engines/base.py`
      `run_backtest` ~987–1345).

### 1.4 Inside `BaseEngine.run_backtest` (crypto)

Note: `runner.main` already fetched bars and wrapped them in `_AutoLoader`.
`BaseEngine.run_backtest` calls `loader.fetch` again (~1015–1021); with
`_AutoLoader` that returns the same snapshot (not a second network fetch).

Then:

1. Optional fundamental/event enrichment (not used for OKX spot).
2. `signal_engine.generate(data_map)`.
3. `_align(...)` — **1-bar signal shift** + weight normalisation.
4. `evaluation_start_index` trims warm-up from the evaluation window.
5. `_execute_bars` — fills at bar open.
6. Metrics (`backtest/metrics.py` `calc_metrics`), rebalance notes, risk x-ray,
   optional validation.
7. `_write_artifacts` → `artifacts/*`.
8. `write_run_card` → `run_card.json` / `run_card.md`.

### 1.5 `config.json` fields that control this backtest

From the example run + schema / skill:

| Field | Role |
| --- | --- |
| `source` | Loader selection (`okx` here). Schema: `BacktestConfigSchema.source`. |
| `codes` | Universe (`BTC-USDT`). |
| `start_date` / `end_date` | Data window passed to `DataLoader.fetch`. |
| `evaluation_start_date` / `warmup_bars` | Evaluation trim after signals (`evaluation_start_index` in `engines/base.py`). Mutually exclusive. |
| `interval` | Bar size (`1D`). |
| `initial_cash` | Starting capital (default `1_000_000`). |
| `commission` | Crypto: sets both maker/taker unless `maker_rate`/`taker_rate` set (`CryptoEngine.__init__`). |
| `slippage` | Crypto adverse price slip (`CryptoEngine.slippage_rate`). |
| `maker_rate` / `taker_rate` | Optional explicit fee sides (skill text; `CryptoEngine`). |
| `funding_rate` / `perpetual_strict` / `funding_mode` / `margin_mode` | Perp/funding path; bare spot ignores funding unless opted in (`CryptoEngine.funding_enabled`). |
| `engine` | `"daily"` vs `"options"`. |
| `position_adjustment` | `"hold"` vs `"rebalance"`. |
| `rebalance_mask` / `rebalance_tolerance` | Rebalance schedule / band. |
| `extra_fields` / `fundamental_fields` | Equity extras; OKX ignores / null. |
| `optimizer` / `optimizer_params` | Weight optimiser after align. |
| `intentional_signal_delay_bars` | Declared extra delay checked by `validate_signal_timing`. |
| `validation` | Optional post-run statistical tests. |
| `benchmark` | Optional external benchmark; else equal-weight basket of codes. |
| `execution_cost_multiplier` / `extra_slippage_bps` | Global fee/slip multipliers (`BaseEngine._execution_commission` / `_execution_price`). |
| `signal_parameters` | Kwargs to `SignalEngine(**parameters)`. |
| `artifact_id` / `bench_type` | Optional strategy-store bench recording (`backtest_tool._record_bench_if_declared`). |

Fields present in the example but not schema-required stay allowed
(`BacktestConfigSchema.model_config = extra="allow"`). Unrecognized keys may
produce a run-card warning (`_unrecognized_config_warning`).

---

## 2. Signals

### 2.1 Required contract

Documented in `agent/src/skills/strategy-generate/SKILL.md` (“SignalEngine Contract”)
and enforced by the runner:

- Class name: **`SignalEngine`**
  (`runner.main` looks up `getattr(signal_module, "SignalEngine")` ~1589–1591).
- Constructor: all `__init__` params must have defaults so the runner can call
  `SignalEngine()` / `SignalEngine(**signal_parameters)`
  (`_validate_signal_engine_class` ~894–911).
- Method: **`generate(self, data_map) -> Dict[str, pd.Series]`**.
- Input `data_map`: `code -> DataFrame` with at least
  `open, high, low, close, volume` on a `DatetimeIndex` (OKX path; skill text).
- Output: every value must be a `pd.Series` (`BaseEngine.run_backtest` ~1032–1046).
- Index of each series must align with that code’s bar index (skill hard
  constraint; engine reindexes in `_align`).

AST sandboxing: `_validate_signal_engine_source` / `_scan_runtime_reachable`
reject unsafe top-level / runtime patterns before import (`runner.py` ~860–891).

### 2.2 Position / signal values

Skill contract (`strategy-generate/SKILL.md` ~66–69):

- Range **`[-1.0, 1.0]`**
- `1.0` = fully long, `0.5` = half long, `0.0` = flat, `-1.0` = fully short
- Legacy `{-1, 0, 1}` treated as −100% / 0% / 100%

Engine clip: `_align` clips to `[-1, 1]` then normalises so
`sum(abs(weights)) <= 1.0` (`engines/base.py` `_align` ~347–374).

Project screening rule (long/cash only) is a **policy** constraint on generated
strategies, not a hard reject in `CryptoEngine.can_execute` (crypto allows
long/short; `crypto.py` `can_execute` ~139–141). The example
`SignalEngine` clips to `[0, 1]`.

### 2.3 Example run implementation

`~/.vibe-trading/runs/.../code/signal_engine.py`:

- `SignalEngine.generate` computes SMA20 vs SMA50 on `close`.
- Returns `1.0` when fast > slow, else `0.0`.
- Explicitly does **not** shift; comments state the engine fills at next open.

---

## 3. Execution timing

### 3.1 Rule

Signal computed from data through **close of bar t** must **not** be shifted in
`signal_engine.py`. The engine fills that target at the **open of bar t+1**.

Enforced in three places:

1. **Skill + example comments** (`strategy-generate/SKILL.md`; run’s
   `signal_engine.py` docstring).
2. **Static check** `validate_signal_timing` / `output_delays`
   (`agent/backtest/signal_timing.py`) — rejects undeclared positive
   `.shift` / slice delays on returned targets (`signal_timing_double_delay`).
3. **Runtime shift** in `_align` (`engines/base.py` ~338–355):
   ```
   shifted_vals[0] = 0.0
   shifted_vals[1:] = sig_vals[:-1]
   ```
   Docstring: “Signal is shifted by 1 bar (next-bar-open semantics)”.

Run card records this for daily engine
(`run_card.write_run_card` → `signal_timing.engine_delay_bars = 1`, ~239–244).

### 3.2 Fill price and bar

After align + evaluation trim, `_execute_bars` (~1349+) for each timestamp `ts`:

- Sizes orders using open-mark equity (`_calc_open_equity`).
- Opens/closes via `_plan_open_order` / `_rebalance` / `_close_position`.
- Execution price path:
  - `execution_open(bar)` → `float(bar["open"])` (`BaseEngine.execution_open` ~940–942;
    non-strict crypto uses this).
  - Then `_execution_price` → optional `extra_slippage_bps` + `apply_slippage`
    (`~697–703`, crypto `apply_slippage` ~156–160).

So a signal true on bar **t** becomes the **target on bar t+1** after `_align`,
and fills at **t+1’s open** (plus slippage).

Example evidence: first fill in `artifacts/fills.jsonl` is
`2018-01-01T16:00:00`, `action=open`, `execution_price=13167.6` with
`evaluation_start_date=2018-01-01` — i.e. the first evaluated bar’s open,
driven by the shifted prior-bar signal.

### 3.3 Hold vs rebalance

With `position_adjustment="hold"` (this run), same-direction target changes are
**not** resized; only flat/reverse triggers a close/open
(`_execute_bars` hold branch; dropped resizes recorded as
`dropped_target_adjustments`). `"rebalance"` executes target changes subject to
mask/tolerance.

### 3.4 Funding / liquidation hooks vs fills

`after_rebalance_bar` calls `on_bar` **after** normal fills on that bar
(`engines/base.py` ~836–846; `CryptoEngine.on_bar` ~634–650). Funding/liquidation
therefore see post-fill positions on that timestamp.

---

## 4. Costs (crypto)

### 4.1 Where defaults are set

`CryptoEngine.__init__` (`agent/backtest/engines/crypto.py` ~57–62):

| Config key | Attribute | Default if key absent |
| --- | --- | --- |
| `maker_rate` else `commission` | `maker_rate` | `0.0002` |
| `taker_rate` else `commission` | `taker_rate` | `0.0005` |
| `slippage` | `slippage_rate` | `0.0005` |
| `funding_rate` | `funding_rate` | `0.0001` (only applied if `funding_enabled`) |

Skill text (`strategy-generate/SKILL.md` ~199): for crypto, `commission` sets
both fee sides unless maker/taker override; bare spot pairs do **not** pay
funding by default (`funding_enabled` ~90–105).

### 4.2 How `config.json` overrides (example run)

```json
"commission": 0.005,
"slippage": 0.0
```

→ `maker_rate = taker_rate = 0.005`, `slippage_rate = 0.0`.
Metrics confirm: `crypto_maker_rate=0.005`, `crypto_taker_rate=0.005`,
`crypto_funding_pnl=0.0` (`artifacts/metrics.csv`).

Round-trip fee at these rates (open taker + close maker, non-strict) ≈
`0.005 + 0.005 = 1.0%` of notional, matching the user’s 1% RT request with
zero slippage.

### 4.3 How fees are charged

1. `calc_commission(size, price, direction, is_open)` (`crypto.py` ~147–154):
   - Non-strict: **taker** on open (`is_open=True`), **maker** on close.
   - Strict perpetual: always taker.
   - Amount: `size * price * rate`.
2. Multiplied by `execution_cost_multiplier` in
   `BaseEngine._execution_commission` (~690–695).
3. Open: `order.cost = margin + commission`; `self.capital -= order.cost`
   (`_OpenOrder.cost` ~82–85; `_execute_open_order` ~2242).
4. Close: `self.capital += margin + pnl - exit_comm` (`_close_position` ~2340).
5. Slippage adjusts the **fill price** unfavourably:
   `price * (1 + direction * slippage_rate)` (`apply_slippage` ~156–160),
   then sizing/fees use that price.
6. Fee appears on each fill as `fee` in `artifacts/fills.jsonl`
   (`_write_artifacts` ~2546–2560).

---

## 5. Data loading (OKX daily)

### 5.1 Fetch path

1. `runner.fetch_data_map` → `_fetch_source_data_map` (`runner.py` ~2123–2330).
2. `source="okx"` → `_get_loader("okx")` via
   `get_loader_cls_with_fallback` / registry (`loaders/registry.py`
   `@register` on `loaders/okx.py` `DataLoader`, `name = "okx"`).
3. Crypto fallback chain if okx unavailable: `okx → binance → ccxt → yfinance → local`
   (`FALLBACK_CHAINS["crypto"]` in `registry.py` ~248).
4. `DataLoader.fetch(codes, start_date, end_date, interval=...)`
   (`okx.py` ~138–215):
   - Maps interval (`1D` → OKX `bar=1D`).
   - Paginated REST: prefers `/market/history-candles` for deep history
     (`_should_use_history`, `_fetch_candles`, `_paginate`).
   - Optional local cache via `cached_loader_fetch` (`loaders/base.py`).

### 5.2 Start / end date application

In `okx.py` `fetch` / `_paginate` (~177–178, ~394–397):

- `start_ts = Timestamp(start_date)` as ms.
- `end_ts = Timestamp(end_date) + 1 day` as ms (exclusive upper bound).
- After parse: `df = df[(df.index >= start_dt) & (df.index < end_dt)]`.

So bars whose index is on `end_date` itself are kept; bars on/after the next
calendar day are dropped.

`evaluation_start_date` does **not** trim the loader; it only drops leading
bars from the **evaluation** window after `generate` + `_align`
(`evaluation_start_index`). Warm-up bars **do** reach `SignalEngine.generate`.

### 5.3 Meaning of bar timestamp `16:00 UTC`

`okx.py` `_paginate` comment (~381–387):

> OKX daily open is UTC+8 midnight (= 16:00 UTC). Keep absolute UTC timestamps…

Implementation stores OKX candle `ts` as naive UTC-converted datetimes and uses
them as the index. Example OHLCV rows are stamped `… 16:00:00`. That stamp is
the exchange candle **open time** (OKX candle convention), not the close time.

Therefore a row `2022-12-31 16:00:00` is the daily bar that **opens** at that
instant (UTC+8 next midnight), and its `close` is known only when that candle
closes ~24h later. The backtest still treats `close` on that index as the
decision close for that bar, then executes at the **next** bar’s `open` —
consistent with “signal on close of t → fill open of t+1” on this index.

### 5.4 Can data after `end_date` reach the strategy?

- **Loader filter:** no rows with `index >= end_date + 1 day` from OKX
  pagination/slice (see above). Example last OHLCV row:
  `2022-12-31 16:00:00` for `end_date=2022-12-31`.
- **Caveat:** because the stamp is the **open** of a UTC+8 calendar day, the
  last included bar’s OHLC window extends into the following UTC+8 day. Whether
  that counts as “data after end_date” depends on whether `end_date` is read as
  a calendar label or as “no price formation after that UTC midnight.” The code
  only enforces the **index &lt; end_date+1day** cut.
- **Benchmark path:** `BaseEngine.run_backtest` may call `resolve_benchmark`
  with the same `start_date`/`end_date` (~1115–1122). That is separate from the
  strategy `data_map`. UNCLEAR whether every benchmark loader applies the same
  exclusive end bound as OKX without reading each benchmark source.
- **No global hard screening cap** exists beyond `config.end_date` (see §7a).

---

## 6. Run records

Layout of `~/.vibe-trading/runs/20261207_120418_16_96a210/`:

| Path | Writer / purpose |
| --- | --- |
| `req.json` | `RunStateStore.save_request` — user prompt + session context. |
| `state.json` | `mark_success` / `mark_failure` — lifecycle (`success` here). |
| `run_manifest.json` | `write_run_manifest` — tools/skills hashes, package versions, prompt hash. |
| `llm_usage.json` | `UsageLedger` / `_write_llm_usage` — provider, model, per-iteration and total tokens. |
| `strategy_provenance.json` | `record_written_target` — which model wrote `config.json` / `signal_engine.py`. |
| `config.json` | Agent `write_file` — backtest configuration. |
| `code/signal_engine.py` | Agent `write_file` — strategy. |
| `run_card.json` / `run_card.md` | `write_run_card` — Trust Layer summary, scalar metrics, hashes, warnings, signal timing. |
| `logs/runner_stdout.txt` / `runner_stderr.txt` | Subprocess capture (`Runner` / timeout helper in `backtest_tool`). Stdout includes printed scalar metrics JSON. |
| `artifacts/ohlcv_*.csv` | `_write_artifacts` — bars seen by the engine. |
| `artifacts/equity.csv` | Equity, drawdown, benchmark equity, active return. |
| `artifacts/positions.csv` | Post-fill actual weights. |
| `artifacts/target_positions.csv` | Post-align (shifted) target weights. |
| `artifacts/trades.csv` | Entry/exit rows per round trip. |
| `artifacts/fills.jsonl` | Immutable per-fill evidence (price, fee, reason). |
| `artifacts/metrics.csv` | Flat metrics row (`calc_metrics` + engine diagnostics). |
| `artifacts/rebalance_notes.json/.md` | Target-change vs executed rebalance evidence. |
| `artifacts/risk_xray.json/.md` | Concentration / vol / drawdown x-ray. |
| `artifacts/identity_evidence.json` | Identity ledger (`product/identity`) — authorized symbols for the run. |
| `tool-results/<sha256>/…` | Oversized tool payloads persisted by result artifact helpers (`product/result_artifacts.py`). |
| `artifacts/validation.json` | Only if `config.validation` set (not in this run). |
| Perpetual evidence files | Only if `perpetual_strict` (`CryptoEngine._write_artifacts`). |

Metrics of note for this path: `calc_metrics` in `agent/backtest/metrics.py`
(annualisation for okx uses 365 days — `_TRADING_DAYS["okx"]=365`). Crypto fee
diagnostics added via `CryptoEngine._engine_diagnostics`.

---

## 7. Extension points (prefer new files)

Smallest hooks that avoid editing upstream Vibe-Trading modules where possible.

### (a) Hard data end-date cap (screening zone)

**Goal:** refuse or clip any bars after a fixed calendar end (e.g. 2022-12-31)
even if a prompt/`config.json` asks for more.

**Smallest new-file hooks (prefer in order):**

1. **`lab/backtest/screening_preset.py`** (new): function
   `apply_screening_data_cap(config) -> config` that forces
   `end_date = min(requested, SCREENING_END)` before the agent writes config /
   before invoking backtest. Zero upstream edits; relies on process discipline
   (skill/CLI wrapper).
2. **`lab/backtest/capped_loader.py`** (new): thin wrapper with `fetch(...)`
   that calls OKX (or any loader) then
   `frame = frame[frame.index <= cap]`, plus a lab entry script that builds an
   `_AutoLoader`-like object and calls `CryptoEngine.run_backtest` / a copy of
   the runner orchestration. Avoids patching `okx.py`.
3. If an in-engine guard is required without touching registry:
   **`lab/backtest/screening_crypto_engine.py`** subclassing `CryptoEngine`,
   override `prepare_market_data` (`BaseEngine.prepare_market_data` ~640–651)
   to clip `data_map` and raise if any index exceeds the cap. Wire via a lab
   runner that instantiates this engine instead of `_create_market_engine`.

Upstream `okx.py` already exclusives on `end_date+1day`; the gap is lack of a
**global** cap independent of user config.

### (b) Fixed screening cost / benchmark preset

**Goal:** always use the lab’s screening cost (e.g. 1% RT) and benchmark rules.

**Smallest hook:** new file **`lab/presets/crypto_screening_config.json`** (or
`.py` returning a dict) documenting:

- `commission: 0.005`, `slippage: 0.0` (→ 50 bps each side via maker=taker),
  or explicit `maker_rate`/`taker_rate` + `slippage`,
- `source: "okx"`, `position_adjustment: "hold"`,
- fixed `end_date` / `evaluation_start_date`,
- optional `"benchmark": "BTC-USDT"` or leave default equal-weight basket
  (already BTC-only in the example).

Inject by a lab wrapper around config writing, or by extending a **local**
skill under `lab/skills/` that the agent is told to load instead of editing
`agent/src/skills/strategy-generate/SKILL.md`.

`execution_cost_multiplier` / `extra_slippage_bps` on `BaseEngine` are
additional knobs if relative stress tests are needed without changing base
rates.

### (c) Automatic trial log

**Goal:** append one structured row per finished backtest (run id, config hash,
key metrics, cost settings).

**Smallest hooks:**

1. **`lab/backtest/trial_log.py`** (new): `append_trial(run_dir)` reads
   `config.json`, `artifacts/metrics.csv`, `run_card.json` and appends JSONL
   under `lab/trials.jsonl` (or `~/.vibe-trading/lab/trials.jsonl`).
2. Call it from a **lab CLI wrapper** after `vibe-trading run`, or from a thin
   wrapper around `run_backtest` in
   **`lab/tools/backtest_with_trial_log.py`** that imports
   `src.tools.backtest_tool.run_backtest`, runs it, then `append_trial` — no
   edit to `backtest_tool.py`.
3. Alternate engine-side hook without touching base.py: subclass
   `CryptoEngine`, override `run_backtest` to `metrics = super().run_backtest(...);
   append_trial(...); return metrics` in a lab runner.

Avoid relying solely on the LLM to remember logging.

---

## Files opened for this map

### Repository (Read / Grep content)

- `pyproject.toml` (scripts section)
- `AGENT_CONTRIBUTOR_GUIDE.md`
- `agent/cli/__main__.py`
- `agent/cli/main.py`
- `agent/cli/commands/dispatch.py`
- `agent/cli/commands/execution.py`
- `agent/cli/commands/core.py` (prompt/`run` parser via Grep)
- `agent/backtest/runner.py`
- `agent/backtest/signal_timing.py`
- `agent/backtest/metrics.py`
- `agent/backtest/run_card.py`
- `agent/backtest/engines/base.py`
- `agent/backtest/engines/crypto.py`
- `agent/backtest/engines/china_a.py` (Grep only: commission defaults)
- `agent/backtest/loaders/okx.py`
- `agent/backtest/loaders/registry.py`
- `agent/backtest/loaders/base.py`
- `agent/src/tools/backtest_tool.py`
- `agent/src/skills/strategy-generate/SKILL.md`
- `agent/src/core/state.py`
- `agent/src/core/runner.py`
- `agent/src/agent/runtime.py`
- `agent/src/config/paths.py`
- `agent/src/product/usage.py`
- `agent/src/product/write_targets.py`
- `agent/src/product/result_artifacts.py`

### Example run (`~/.vibe-trading/runs/20261207_120418_16_96a210/`)

- `config.json`
- `code/signal_engine.py`
- `req.json`
- `state.json`
- `run_manifest.json` (head)
- `llm_usage.json` (keys / sample structure)
- `strategy_provenance.json`
- `artifacts/identity_evidence.json`
- `artifacts/ohlcv_BTC-USDT.csv` (head/tail)
- `artifacts/fills.jsonl` (head)
- `artifacts/metrics.csv` (head)
- `logs/runner_stdout.txt` (head)
- Full tree via `ls` / `find` (including `artifacts/`, `code/`, `tool-results/`)
