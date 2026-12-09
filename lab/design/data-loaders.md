# How the engine selects and calls data loaders

Read-only map of loader selection, the data gateway, disk caching, OKX bar
timestamps, and how `artifacts/ohlcv_*.csv` reach the screening gate.
Claims cite file path + line. Where the source does not settle a question,
this document says **cannot be determined from the source** instead of guessing.

Context for this note: a screening-style run that fetched OKX for three symbols
failed with `TimeoutError: Data gateway deadline exceeded` at
`agent/src/data_gateway/reads.py:159`, raised from a loader `fetch` invoked via
`runner.py` `_fetch_source_data_map` (~2211).

---

## 1. How the runner picks a loader (call path)

### Config fields

`BacktestConfigSchema` requires `codes`, `start_date`, `end_date`, and accepts
`source` (default `"tushare"`), `interval` (default `"1D"`), plus many other
fields (`agent/backtest/runner.py:88-127`).

`source` must be a member of `VALID_SOURCES` or validation raises
(`runner.py:220-225`; set defined in `agent/backtest/loaders/registry.py:36-65`).

### Call path from `main` to `fetch`

1. `main(run_dir)` loads/validates `config.json`, loads `SignalEngine`, then calls
   `fetch_data_map(config, roots=roots)` (`runner.py:1600`).
2. `fetch_data_map` deep-copies config; if `frozen_data_manifest` is set, loads
   frozen frames and returns early (`2123:2158`). Otherwise, under
   `ohlc_price_policy(...)`, calls `_fetch_source_data_map(config)` (`2159:2160`).
3. `_fetch_source_data_map` (`2163+`):
   - Reads `source`, `codes`, `interval` (`2164:2166`).
   - Handles `local:` code prefixes (`2168:2179`).
   - If `source == "auto"`: `_fetch_auto(...)` groups codes by market/source and
     uses `resolve_loader(market)` per group (`2182:2192`; auto path ~2057).
   - Else (explicit source, e.g. `"okx"`):
     - `fetch_interval = source_interval(requested_interval)` (`2194`).
     - `codes = _normalize_codes(codes, source)` — for `okx`/`ccxt`, uppercases and
       rewrites `/` → `-` (`2195`, `1005:1017`).
     - `loader = _get_loader(source)()` (`2197`).
     - `_get_loader` → `get_loader_cls_with_fallback(source)` (`987:1002`,
       `registry.py:641+`), which calls `_ensure_registered()`, looks up
       `LOADER_REGISTRY[source]`, constructs an instance, and if unavailable may
       walk market fallbacks (unless `is_no_network_fallback_source`).
     - **Fetch:** `loader.fetch(codes, start_date, end_date, fields=...,
       interval=fetch_interval)` then `_prepare_data_map(...)` (`2210:2219`).
4. `_prepare_data_map` resamples if needed and runs `validate_ohlc` on each frame
   (`2333:2345`).
5. Missing symbols may trigger runtime fallbacks via `FALLBACK_CHAINS` and
   `LOADER_REGISTRY[fallback_source]().fetch(...)` (`2253:2298`), unless the
   primary source is in `_NO_NETWORK_FALLBACK_SOURCES` (`registry.py:156-158`).

### Registry and code → market mapping

- Loaders self-register with `@register` into `LOADER_REGISTRY` keyed by
  `cls.name` (`registry.py:68-78`).
- `_ensure_registered()` lazily imports a **hardcoded** module list
  (`registry.py:81-137`).
- Symbol → market uses patterns in `agent/backtest/engines/_market_hooks.py`
  (e.g. `BASE-USDT` → `"crypto"` at `_MARKET_PATTERNS` ~167-185; `matched_market`
  ~463). Crypto auto chain: `["okx", "binance", "ccxt", "yfinance", "local"]`
  (`registry.py:248`).

---

## 2. Can a new loader be registered from outside `agent/`?

### What registration does

`@register` always:

1. Wraps `cls.fetch` with `loader_read` unless already marked
   (`registry.py:73-76`).
2. Sets `LOADER_REGISTRY[cls.name] = cls` (`77`).

There is **no** public plugin hook that scans `lab/`. Discovery for a normal
backtest process is only:

- importing a module listed in `_loader_modules` (`registry.py:101-128`), or
- some other code path that imports a module which executes `@register`.

### Can `lab/` register without editing upstream?

**Partially, with hard limits:**

| Requirement | Source fact |
| --- | --- |
| Appear in `LOADER_REGISTRY` | Possible if something imports a `lab/` module that calls `@register` *before* `fetch_data_map`. The runner/backtest path itself does **not** import `lab/`. |
| Pass `config.json` validation | `source` must already be in `VALID_SOURCES` (`runner.py:220-225`). That set is hardcoded in `registry.py:36-65`. A new name such as `"binance_archive"` is rejected unless `VALID_SOURCES` is edited (or an existing name is reused). |
| Be used under `source="auto"` | Must also be present (and preferably early) in `FALLBACK_CHAINS` for the market (`registry.py:179+`). Editing that dict is an upstream change. |
| Be discovered automatically | Must be added to `_loader_modules` (`registry.py:101-128`), an upstream change. |

**Smallest upstream change for a new source name** (from the above):

1. Add the source string to `VALID_SOURCES` (`registry.py:36-65`).
2. Add the module path to `_loader_modules` (`registry.py:101-128`) **or** guarantee an import of the lab module before fetch (lab-side only; fragile for `python -m backtest.runner`).
3. Optionally insert the name into `FALLBACK_CHAINS["crypto"]` if auto-routing is required (`registry.py:248`).

**Alternatives that avoid a new source name** (from source, not recommendations beyond what exists):

- Reuse `source="local"` and the Data Bridge YAML local loader
  (`local_loader.py:286-324`, config under `~/.vibe-trading/data-bridge/` as
  described in `registry.py:140-146`). Format/config constraints are those of
  the local loader, not Binance zip archives.
- Reuse an existing registered name (e.g. `"binance"`) by importing a lab class
  that also `@register`s as `name = "binance"` after `_ensure_registered`,
  overwriting `LOADER_REGISTRY["binance"]`. That is possible because register
  assigns into the dict (`77`), but it would replace the CCXT Binance loader
  (`binance_loader.py:23-28`). Side effects on auto-fallback and other callers
  **cannot be fully determined** from a static read alone.

---

## 3. Loader interface and return format

### Protocol (`DataLoaderProtocol`)

`agent/backtest/loaders/base.py:1040-1075`:

| Member | Role |
| --- | --- |
| `name: str` | Registry key / provenance |
| `markets: set[str]` | Declared markets (auto/fallback metadata) |
| `requires_auth: bool` | Auth expectation |
| `is_available(self) -> bool` | Usability probe |
| `fetch(self, codes, start_date, end_date, *, interval="1D", fields=None) -> dict[str, pd.DataFrame]` | OHLCV fetch |

Docstring return shape: mapping
`{symbol: DataFrame(trade_date, open, high, low, close, volume)}`
(`1072:1074`). That describes columns with a `trade_date` index name in practice
(OKX sets index name via `set_index("trade_date")` at `okx.py:391`).

### Post-fetch sanitization

`_prepare_data_map` → `validate_ohlc` (`runner.py:2333-2345`;
`base.py:284-359`):

- Requires columns `open`, `high`, `low`, `close` (`327:329`).
- Drops structurally invalid / non-positive / infinite bars by default.
- Does **not** itself document timezone, open-vs-close semantics, or required
  sort order.

### Concrete OKX return (reference for crypto daily)

`okx.py:380-399` (and comment `381-382`):

- Index: `pd.to_datetime(..., unit="ms", utc=True).dt.tz_convert(None)` →
  **timezone-naive timestamps that encode absolute UTC**.
- Comment: **"OKX daily open is UTC+8 midnight (= 16:00 UTC)"** — i.e. the
  index is the **bar open** time, not close.
- Columns kept: `open`, `high`, `low`, `close`, `volume` (numeric).
- Sorted ascending: `.sort_index()` (`391`).
- Duplicates: `~df.index.duplicated(keep="last")` (`392`).
- Filtered to `[start_dt, end_dt)` on that index (`394-396`).

Exact dtypes after `pd.to_numeric` are float-like for OHLC/volume; precise numpy
dtype strings **cannot be determined** beyond “numeric / coerce” without
executing the loader.

---

## 4. Data gateway: coverage, deadlines, local files

### Does every loader call go through it?

**Every `@register`’d loader’s `fetch` is wrapped** with
`src.data_gateway.reads.loader_read` at registration (`registry.py:73-76`),
unless `fetch` already has `gateway_public_read` set.

`loader_read` (`reads.py:203-252`):

- If `owned_source` context is true → call the raw `fetch` inline (`214-215`).
- Else → `read(gateway, "loader:" + self.name, {}, lambda: function(...),
  cacheable=False)` (`223`).
- Large code lists are chunked by `gateway.config.http_batch_symbols`
  (default 4) (`221-241`).

So **local loaders are also wrapped** when registered the normal way
(`local_loader.py` uses `@register` at `286`). Nested work *inside* an owned
gateway slot can bypass re-queueing via `owned_source`
(`service.py:316` sets it; `reads.py:71-72`, `214-215`).

### Deadline / `source_timeout` values

From `agent/src/data_gateway/config.py` `Config` defaults (`17-35`) and
`from_env` (`50-95`):

| Field | Default | Env override |
| --- | --- | --- |
| `source_timeout` | `6` seconds | `VIBE_GATEWAY_SOURCE_TIMEOUT` (0.1–30) |
| `request_timeout` | `15` seconds | `VIBE_GATEWAY_REQUEST_TIMEOUT` (0.2–60) |
| `http_batch_symbols` | `4` | `VIBE_GATEWAY_HTTP_BATCH_SYMBOLS` |
| `cache_dir` | `~/.vibe-trading/cache/gateway` | `VIBE_GATEWAY_CACHE_DIR` |

In `read()` (`reads.py:106-159`):

- Outer deadline: `until = time.monotonic() + gateway.config.request_timeout`,
  optionally tightened by `source_deadline` context (`108-111`).
- Execution uses
  `min(remaining, gateway.config.source_timeout)` for `gateway.invoke`
  (`121`).
- Waiting on the flight: `flight.result(timeout=max(0, until - time.monotonic()))`
  (`155`).
- On wait timeout: `TimeoutError("Data gateway deadline exceeded; retry shortly")`
  (`157-159`) — the message cited in the failure context.

### Would a local-file-only loader still be subject?

**Yes, if registered via `@register`:** its `fetch` still goes through
`loader_read` → `read(..., cacheable=False)` and therefore the same
request/source deadlines. A fast local read that finishes inside the budget
succeeds; a slow one can still raise the same `TimeoutError`. Bypassing the
gateway without editing upstream would require calling an unwrapped method or
setting `owned_source` — neither is a documented public loader API for
third-party registration.

Separately, OKX also applies its own fetch budget
(`OKX_FETCH_BUDGET_S` default 90s, `okx.py:74`, `304-307`), but the **gateway
wrapper can expire earlier** (default request window 15s).

---

## 5. Caching between runs

### Gateway cache

`loader_read` always passes `cacheable=False` (`reads.py:223`, `235-240`).
Comments state DataFrames are not persisted as public gateway snapshots
(`203-207`). Gateway disk cache (`Config.cache_dir`, default
`~/.vibe-trading/cache/gateway`) therefore does **not** cache loader OHLCV
frames for registered loaders.

### Opt-in loader parquet cache

Separate mechanism in `backtest.loaders.base`:

- Enabled only when `VIBE_TRADING_DATA_CACHE` resolves to bool `True`
  (`env_schema.py:281`; `loader_cache_enabled` at `base.py:588-598`; default
  **False**).
- Root: `VIBE_TRADING_DATA_CACHE_ROOT` if set, else
  `~/.vibe-trading/cache/loaders` (`601-618`).
- Path layout: `{root}/{sanitized_source}/{sha256}.parquet` (`643-662`).
- OKX uses `cached_loader_fetch(...)` per symbol (`okx.py:194-210`), so when
  the opt-in flag is on, successful non-empty frames can be reused across runs
  for the same key (source/symbol/timeframe/dates/fields), subject to
  `loader_cache_range_is_final` rules (`665-677`).

### Runner

`fetch_data_map` / `_fetch_source_data_map` do not implement their own on-disk
cache beyond what loaders/gateway provide. Frozen runs use
`frozen_data_manifest` instead (`2145-2158`).

---

## 6. OKX daily labels vs screening gate / policy cutoff

### OKX

- Daily bar index = **open** time, stored as **naive UTC** equal to 16:00 UTC
  for the UTC+8 daily open (`okx.py:381-387`).
- Screening policy comment matches that: “Daily OKX bars are stamped at the
  open (16:00 UTC)” (`lab/screening/policy.py:30-32`).
- `end_date` default `"2022-12-30"` is chosen so that
  `max_open + 1D <= cutoff_utc` for those stamps (`policy.py:30-32`,
  `end_date` at `32`).

### Gate (`lab/screening/gate.py`)

`_check_data_cutoff` (`243-327`):

1. Reads `config.json` `interval` and maps it to a bar length
   (`_INTERVAL_LENGTHS`, `1D`/`1d` → 1 day) (`16-27`, `256-265`).
2. Loads every `artifacts/ohlcv_*.csv` (`275-284`).
3. Normalizes the index to **naive UTC** (`_normalize_index_to_naive_utc`,
   `236-240`, used at `299`): tz-aware → convert to UTC → drop tz.
4. Treats each index timestamp as **bar open**:
   `max_open = index.max()`; `max_close = max_open + bar_length` (`300-301`).
5. **VOID** if `max_close > policy.cutoff_utc` (`302-318`).
   `cutoff_utc` default is `2023-01-01T00:00:00` naive (`policy.py:13-14`).

### Implication for a Binance loader with UTC open times

The gate does **not** special-case OKX. Whatever open times appear in
`ohlcv_*.csv` are used. For **UTC midnight** daily opens:

- A last open of `2022-12-31 00:00:00` yields close `2023-01-01 00:00:00`, which
  is **not** `>` cutoff → allowed under the current strict inequality.
- A last open of `2022-12-30 16:00:00` (OKX-style) yields close
  `2022-12-31 16:00:00` → also allowed; `2022-12-31 16:00:00` would close at
  `2023-01-01 16:00:00` → VOID.

So a Binance UTC-open series must still be written as **open stamps** (not
close stamps) for the gate’s `max_open + interval` rule to mean what policy
intends. Aligning `end_date` with that open convention remains a screening
policy concern (`policy.py:30-32`); the gate only sees the artifact index.

---

## 7. How `artifacts/ohlcv_*.csv` are written and read

### Writer (engine)

After the backtest loop, `BaseEngine.run_backtest` calls `_write_artifacts`
(`engines/base.py:1276-1279`). Implementation (`2447-2465`):

```text
for code, df in data_map.items():
    df.to_csv(out / f"ohlcv_{code}.csv")
```

`data_map` is the same in-memory map used for signals/execution (post-fetch /
sanitize). Crypto engine may override `_write_artifacts` but still calls
`super()._write_artifacts` (`engines/crypto.py:588-620`). Timezone metadata for
the run card is recorded separately when `frame.index.tz is not None`
(`base.py:1293-1296`); OKX frames are naive after `tz_convert(None)`, so they
typically omit that map entry.

### Reader (gate)

`_load_ohlcv_map` / cutoff checks glob `artifacts/ohlcv_*.csv`, derive the
symbol from the filename (`ohlcv_` … `.csv`), and `pd.read_csv(..., index_col=0)`
(`gate.py:566-575`, `287-299`). Fill-price checks use the same map
(`602+`).

The runner does not write OHLCV for the gate through a second path: **fetch →
engine `data_map` → `_write_artifacts` → gate reads those CSVs**.

---

## Summary table (timeout failure context)

| Layer | Role in an `source="okx"` 3-symbol daily fetch |
| --- | --- |
| Config | `source` ∈ `VALID_SOURCES`; dates/interval from `config.json` |
| Registry | `@register` OKX class; `_get_loader("okx")` |
| Gateway | `loader_read` wraps `fetch`; default **15s** request / **6s** source slot |
| OKX loader | Public REST + optional `cached_loader_fetch` (off unless env enables cache) |
| Failure mode | Gateway wait timeout → `TimeoutError` at `reads.py:159` |

A local archive loader registered the normal way would still sit behind the
gateway wrapper; avoiding that timeout class of failures requires finishing
inside the configured budgets and/or raising those `VIBE_GATEWAY_*` limits,
not merely reading files from disk.

---

## 8. Frozen data manifests

Verified entry: when `config["frozen_data_manifest"]` is set,
`fetch_data_map` loads sealed frames and returns early — no
`_fetch_source_data_map`, no registry loader, no data gateway
(`runner.py:2145-2158`). Schema field: `frozen_data_manifest`
(`runner.py:127`). `_prepare_data_map` is not on this branch (defined
`runner.py:2333`; call sites at 2036, 2076, 2098, 2210, 2279 only).

### 8.1 Manifest and frame file formats

**Manifest file type:** JSON text (`json.loads` of the manifest path’s UTF-8
contents) (`frozen.py:277`).

**Required keys (enforced by `load_frozen_frames`):**

| Key | Rule |
| --- | --- |
| `schema_version` | Must equal `1` (`278-279`) |
| `interval` | Must equal `config["interval"]` (default `"1D"`) (`280-281`) |
| `frames` | Mapping; every bare code in `config["codes"]` must have an entry (`283-287`) |

**Per-frame entry (required fields used by the loader):**

| Field | Rule |
| --- | --- |
| `path` | Relative path string under the manifest’s parent directory (`30-35`, `288`) |
| `sha256` | Hex digest of the file bytes; must match on read (`40-41`) |

**Optional / used elsewhere:**

- Frame `timezone` via `calendar_timezone(entry)` (`289`, `172-190`).
- Frame `attrs` copied onto `frame.attrs` (`299-300`).
- Manifest `sources` (passed through as `effective_sources`, defaulting to
  `[config source]`) (`2157`).
- Manifest `caliber_warning` (optional passthrough) (`2157`).
- Manifest `calendar_timezone_groups` (optional; attached to `_AutoLoader`)
  (`2155`).
- Manifest `benchmark_input` (optional; see §8.3) (`233-242`, `245-257`).
- Writer-side extras from research lab (not required by `load_frozen_frames`):
  `source_run`, `strategy_sha256`, `config_sha256`, `source_equity_sha256`,
  `parent_manifest_sha256`, `visible_window`, and per-entry `rows`
  (`research_lab/execution.py:156-172`, `191-196`, `232`, `285-286`).

**Frame files:** CSV bytes read by `read_calendar_csv` (`49-96`, `288-289`):

- `pd.read_csv(..., index_col=0, parse_dates=True, float_precision="round_trip")`.
- Index must become a unique `DatetimeIndex` (`290-291`); sorted ascending
  (`292`).
- Required columns after load: `open`, `high`, `low`, `close`
  (`296-297`). `volume` is **not** required by this check.
- Timezone: if the entry declares `timezone`, the index must already be
  tz-aware and is `tz_convert`’d to that zone (`87-90`). Mixed-offset naive
  calendars without metadata raise (`79-80`, `92-93`).
- **Open vs close stamps:** the frozen loader does **not** reinterpret bar
  labels. Whatever timestamps were sealed in the CSV (for OKX-sourced runs,
  those are the engine’s open stamps — see §6) are what the strategy and
  artifacts see. Open-vs-close semantics are **not re-derived** here.

### 8.2 `roots` / where files must live

`load_frozen_frames` resolves the manifest path, then calls
`safe_run_dir(str(path.parent), roots=roots)` (`275-276`). So the
**directory containing the manifest** (the snapshot root), not merely the
JSON file, must lie under an allowed **run** root.

Allowed run roots (`path_utils.py:193-206`, `_allowed_run_roots` `345-349`):

- Defaults: `agent/runs`, `agent/.swarm/runs`, swarm runs root, `cwd/runs`,
  `~/.vibe-trading/shadow_runs`, `~/.vibe-trading/runs`, and the same under
  `runtime_root`.
- Plus any paths in `VIBE_TRADING_ALLOWED_RUN_ROOTS` / `roots.runs`
  (`53`, `456`, `165-173`).

**Frame files** must resolve under that same snapshot parent:
`read_frozen_input` joins `snapshot / entry["path"]` and rejects escapes with
`is_relative_to(root)` (`32-35`).

**Could they live under `~/.cache/quant-lab/`?** Not with default roots —
that path is not in `_default_run_roots`. It would only work if added via
`VIBE_TRADING_ALLOWED_RUN_ROOTS` (or equivalent configured `roots.runs`).

**Inside the repo?** Only if the snapshot parent is under a listed run root
(e.g. `<repo>/runs/...` when `cwd` is the repo). The repository root itself
is not a default run root.

### 8.3 Benchmark

`load_frozen_benchmark` (`245-257`):

1. `frozen_benchmark_entry(manifest)`: if key `benchmark_input` is absent →
   `None` (no sealed benchmark) (`233-236`). If present, requires
   `path == "benchmark_prices.csv"` (`BENCHMARK_PRICE_FILENAME`) and a
   non-empty string `ticker` (`237-242`, `18-19`).
2. Bytes loaded via `read_frozen_input` from the manifest parent (`250`).
3. If `config["benchmark"]` is set and not `"auto"` and not equal to the
   sealed ticker → `ValueError` (`252-254`).
4. `read_benchmark_prices`: DatetimeIndex, unique, no NaNs; columns must be
   exactly `{"close"}` or `{"open","close"}`; numeric `close` required;
   optional timezone restore; sorted (`214-230`).
5. Windowed with `slice_calendar(..., start_date, end_date)` (`256`).
6. Returned as `FrozenBenchmarkInput(ticker, visible)` and attached to
   `_AutoLoader(..., benchmark_input=reference)` (`2153-2155`).

At engine time (`engines/base.py:1100-1135`): if frozen and
`loader.benchmark_input` is set, the external benchmark is built with
`benchmark_from_prices` only (no fetch). If frozen but no sealed reference
and a ticker is still requested, `resolve_benchmark` is called with
`source="local"` and the frozen `_AutoLoader` (`1115-1123`); see §8.10.

### 8.4 Date-bound check at `runner.py:276`

In `BacktestConfigSchema.validate_run_configuration` (`258-286`): if
`start_date` / `end_date` disagree on timezone presence
(`(start.tz is None) != (end.tz is None)`), validation normally errors.
**Exception:** when `frozen_data_manifest` is set **and** the naive bound
string matches `YYYY-MM-DD` (`276-280`), the validator **returns early**
(skips the “both must have timezones” error). Comment: calendar dates are
relative to the frozen frame’s source timezone; the frozen loader slices
and rejects empty windows.

`start > end` is still checked afterward (`282-285`) when that early return
does not fire; when the early return fires, the `start > end` check is
also skipped for that mixed-tz case.

### 8.5 What `1613` and `1645` skip; gate artifacts

| Site | When frozen | Effect |
| --- | --- | --- |
| `runner.py:1613-1614` | Skips `_maybe_inject_fundamentals_for_factor_panel` | No post-fetch fundamental panel injection in `main`. |
| `runner.py:1645-1653` | Skips re-wrapping the loader in `_AutoLoader` | Frozen path already returned an `_AutoLoader` from `fetch_data_map` (`2153-2156`). |
| `engines/base.py:1026-1028` | Skips `_maybe_enrich_fundamentals` / `_maybe_enrich_events` | Comment: frozen artifacts already contain enrichment the strategy saw. |

**Gate-facing artifacts** still come from the normal engine write path:
`_write_artifacts` writes `ohlcv_*.csv`, `equity.csv`, `positions.csv`,
`target_positions.csv`, fills/trades/metrics as in a live run
(`engines/base.py:1276-1279`, `2447+`). Structure the gate relies on does
**not** change solely because the inputs were frozen; the OHLCV CSVs are
whatever `data_map` held after frozen load + `prepare_market_data`.

### 8.6 Date filtering

`load_frozen_frames` **does** filter: after sort,
`slice_calendar(frame, config["start_date"], config["end_date"])`
(`293`), implemented as `frame.loc[start:].loc[:end]` (inclusive)
(`193-204`). Empty windows raise (`294-295`). Benchmark prices are sliced
the same way (`256`).

### 8.7 Integrity checks and content hashing

**Required on every sealed frame/benchmark read:**

- Path must stay inside the snapshot directory (`34-35`).
- `sha256` of file bytes must equal the entry (`40-41`).

**Optional / writer-recorded hashes** (prove snapshot identity if you keep
them):

- Per-frame and benchmark `sha256` (and often `rows`) in the manifest.
- Research-lab writer also records `strategy_sha256`, `config_sha256`,
  optional `source_equity_sha256`, and trial copies add
  `parent_manifest_sha256` (`execution.py:165-172`, `232`, `285`).

There is **no** single mandatory “manifest content hash” field enforced by
`load_frozen_frames`. You can still identify a snapshot by hashing the
manifest file itself and/or relying on the per-file `sha256` entries (as
`trial` does with `parent_manifest_sha256` / digests at
`execution.py:262-307`).

### 8.8 Upstream writer you can reuse

Yes: `freeze_run` in `agent/src/research_lab/execution.py` (`76-234`).

- Inputs: a completed source run (with `run_card.json` artifact digests) and
  a destination directory.
- Copies verified `artifacts/ohlcv_{symbol}.csv` into `snapshot/frame-*.csv`,
  writes `manifest.json` (`schema_version`, `interval`, `frames`, `sources`,
  strategy/config hashes, optional `benchmark_input` /
  `calendar_timezone_groups` / `source_equity_sha256`).
- Trial helper `trial(...)` (`245+`) clones a sealed snapshot into a local
  trial tree, rewrites windowed CSVs + hashes, sets
  `settings["frozen_data_manifest"]`, and invokes `backtest.runner`.

Also: `write_benchmark_prices` (`frozen.py:207-211`) for benchmark CSV
bytes; not a full manifest writer by itself.

### 8.9 Sanitization vs `_prepare_data_map` / `validate_ohlc`

Frozen path **does** call `validate_ohlc(frame, strategy="raise",
allow_nonpositive_prices=...)` (`frozen.py:298`). That is stricter than the
live path’s default `"drop"` inside `_sanitize_data_map`
(`runner.py:2343-2345`).

Frozen path **does not** call `_prepare_data_map` / `resample_bars`. So
relative to the live sanitize pipeline:

| Check | Frozen `load_frozen_frames` |
| --- | --- |
| OHLC presence | Yes (`296-297`) |
| `validate_ohlc` invariants | Yes, `"raise"` (`298`) |
| Resample to `config.interval` | **No** (interval only compared for equality with the manifest) (`280-281`) |
| Drop empty after resample | N/A |
| Require `volume` | **No** |
| Strip extra columns | **No** — extra columns remain if present in the CSV |
| Gateway / loader cache | **No** |

What reaches the engine afterward: the sliced, sorted, OHLC-validated frames
(plus `attrs`), then `loader.fetch` returns the snapshot
(`_AutoLoader.fetch`, `2383-2417`, `inner=None` on the frozen construct),
then `prepare_market_data` (`base.py:1029`). Default `prepare_market_data`
returns `data_map` unchanged (`base.py:640-651`); a market subclass may
override it. Whether `CryptoEngine` overrides it was **not checked** in this
pass.

### 8.10 Network calls on the frozen path

**Read for this section:** `runner.py` (`fetch_data_map` frozen branch,
`main` skips at 1613/1645), `frozen.py` (entire module),
`engines/base.py` benchmark block `1100-1135` and artifact write,
`benchmark.py` (`resolve_benchmark`, `_fetch_benchmark`),
`research_lab/execution.py` (`freeze_run` / `trial` writers),
`path_utils.py` (`safe_run_dir` / run roots).

**Not read in depth for this section:** full `CryptoEngine` / market-engine
bodies beyond `prepare_market_data` call site, metrics internals, exchange
calendars modules, data gateway service (frozen fetch does not enter it).

Observed call sites:

| Step | Network? |
| --- | --- |
| `load_frozen_frames` / `load_frozen_benchmark` | Disk + hash only (`frozen.py:28-42`, `260-301`) |
| `_AutoLoader` with `inner=None` (frozen construct) | Snapshot only; missing symbols are not fetched (`2407-2417`) |
| Benchmark when `benchmark_input` present | `benchmark_from_prices` only (`base.py:1110-1111`) |
| Benchmark when frozen, no sealed reference, ticker requested | `resolve_benchmark(..., source="local", loader=AutoLoader)` (`1115-1123`). `_fetch_benchmark` tries `loader.fetch`; if empty and `allow_fallback=False` (because `local` is a no-network-fallback source), returns empty — **no yfinance** (`benchmark.py:152-166`, `234-246`). Result: equal-weight basket fallback / warning path (`1137-1140`), not a network load. |
| Fundamentals/events enrichment | Skipped when frozen (`base.py:1026-1028`; runner `1613`) |
| Artifact / metrics write | Local filesystem |

**Conclusion from the source read above:** with a properly sealed snapshot
(and especially with sealed `benchmark_input` when an external BTC benchmark
is required), the frozen execution path does not invoke the data gateway or
registry network loaders. A frozen run that requests an external benchmark
**without** `benchmark_input` does not fall through to yfinance under the
`source="local"` + `allow_fallback=False` rules; it fails closed to the
basket benchmark instead.
