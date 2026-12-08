"""Preflight: engine-compatible source/class checks + synthetic smoke tests.

Must pass before trial_guard / create_run_dir so a format error cannot spend a
config slot.
"""

from __future__ import annotations

from typing import Any

import numpy as np
import pandas as pd

from lab.screening.codecheck import check_strategy_source

_SMOKE_BARS = 400
_SMOKE_WARMUP = 100
_SMOKE_CODES = ("AAA-USDT", "BBB-USDT")
_RAGGED_CODES = ("AAA-USDT", "BBB-USDT", "CCC-USDT")
_SMOKE_SEED = 0
_RAGGED_LATE_START_BARS = 60
_RAGGED_GAP_START = 200
_RAGGED_GAP_LEN = 4


def _synthetic_ohlcv(n_bars: int = _SMOKE_BARS, seed: int = _SMOKE_SEED) -> pd.DataFrame:
    """Deterministic positive-price random-walk OHLCV (synthetic only)."""
    rng = np.random.default_rng(seed)
    idx = pd.date_range("2000-01-01", periods=n_bars, freq="D")
    rets = rng.normal(loc=0.0, scale=0.01, size=n_bars)
    close = 100.0 * np.cumprod(1.0 + rets)
    close = np.maximum(close, 1e-6)
    open_ = np.concatenate([[close[0]], close[:-1]])
    high = np.maximum(open_, close) * (1.0 + 0.001)
    low = np.minimum(open_, close) * (1.0 - 0.001)
    low = np.maximum(low, 1e-6)
    volume = np.full(n_bars, 1_000.0)
    return pd.DataFrame(
        {"open": open_, "high": high, "low": low, "close": close, "volume": volume},
        index=idx,
    )


def _ohlcv_on_index(index: pd.DatetimeIndex, seed: int) -> pd.DataFrame:
    """Random-walk OHLCV forced onto a caller-supplied (possibly gapped) index."""
    n_bars = len(index)
    rng = np.random.default_rng(seed)
    rets = rng.normal(loc=0.0, scale=0.01, size=n_bars)
    close = 100.0 * np.cumprod(1.0 + rets)
    close = np.maximum(close, 1e-6)
    open_ = np.concatenate([[close[0]], close[:-1]])
    high = np.maximum(open_, close) * (1.0 + 0.001)
    low = np.minimum(open_, close) * (1.0 - 0.001)
    low = np.maximum(low, 1e-6)
    volume = np.full(n_bars, 1_000.0)
    return pd.DataFrame(
        {"open": open_, "high": high, "low": low, "close": close, "volume": volume},
        index=index,
    )


def _ragged_data_map() -> dict[str, pd.DataFrame]:
    """Three symbols: aligned, late-start (+60 bars), and a 4-bar mid gap."""
    base = _synthetic_ohlcv(seed=_SMOKE_SEED)
    full_idx = base.index
    late_idx = full_idx[_RAGGED_LATE_START_BARS:]
    gap_idx = full_idx.delete(
        list(range(_RAGGED_GAP_START, _RAGGED_GAP_START + _RAGGED_GAP_LEN))
    )
    return {
        _RAGGED_CODES[0]: base,
        _RAGGED_CODES[1]: _ohlcv_on_index(late_idx, seed=_SMOKE_SEED + 1),
        _RAGGED_CODES[2]: _ohlcv_on_index(gap_idx, seed=_SMOKE_SEED + 2),
    }


def _assert_generate_ok(
    engine: Any,
    data_map: dict[str, pd.DataFrame],
    *,
    expected_codes: tuple[str, ...],
) -> None:
    signals = engine.generate(data_map)
    if not isinstance(signals, dict):
        raise ValueError(f"generate() must return dict, got {type(signals).__name__}")
    if set(signals) != set(expected_codes):
        raise ValueError(
            f"generate() keys must be exactly {list(expected_codes)}, got {sorted(signals)}"
        )
    for code, frame in data_map.items():
        series = signals[code]
        if not isinstance(series, pd.Series):
            raise ValueError(f"{code}: expected pd.Series, got {type(series).__name__}")
        if not series.index.equals(frame.index):
            raise ValueError(f"{code}: Series index must equal the frame index")
        tail = series.iloc[_SMOKE_WARMUP:]
        if not np.isfinite(tail.to_numpy(dtype=float)).all():
            raise ValueError(
                f"{code}: non-finite values after the first {_SMOKE_WARMUP} bars"
            )
        values = tail.to_numpy(dtype=float)
        if (values < 0.0).any() or (values > 1.0).any():
            raise ValueError(
                f"{code}: values must stay within [0, 1] after warmup"
            )


def smoke_test_strategy(source: str) -> None:
    """Execute SignalEngine.generate on synthetic frames; raise ValueError on failure."""
    # Private upstream class check (same module as source validation).
    from backtest.runner import _validate_signal_engine_class

    namespace: dict[str, Any] = {"__name__": "signal_engine"}
    exec(compile(source, "<draft_strategy>", "exec"), namespace, namespace)  # noqa: S102
    engine_cls = namespace.get("SignalEngine")
    if engine_cls is None:
        raise ValueError("SignalEngine class missing after exec")
    try:
        _validate_signal_engine_class(engine_cls)
    except Exception as exc:  # noqa: BLE001 — any exception is a failure
        raise ValueError(
            f"engine class check: {type(exc).__name__}: {exc}"
        ) from exc

    engine = engine_cls()
    frame_a = _synthetic_ohlcv(seed=_SMOKE_SEED)
    frame_b = _synthetic_ohlcv(seed=_SMOKE_SEED + 1)
    aligned = {_SMOKE_CODES[0]: frame_a, _SMOKE_CODES[1]: frame_b}
    _assert_generate_ok(engine, aligned, expected_codes=_SMOKE_CODES)

    ragged = _ragged_data_map()
    _assert_generate_ok(engine, ragged, expected_codes=_RAGGED_CODES)


def preflight_strategy(source: str) -> None:
    """Run codecheck then smoke tests; raise ValueError listing every failure."""
    failures: list[str] = list(check_strategy_source(source))
    try:
        smoke_test_strategy(source)
    except Exception as exc:  # noqa: BLE001 — collect alongside codecheck failures
        failures.append(f"{type(exc).__name__}: {exc}")
    if failures:
        raise ValueError("strategy preflight failed:\n" + "\n".join(failures))
