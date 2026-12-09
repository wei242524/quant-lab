"""Screening gate: fail-closed checks over a backtest run directory."""

from __future__ import annotations

import json
import sys
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pandas as pd

from lab.screening.policy import (
    SCREENING,
    ScreeningPolicy,
    snapshot_manifest_digest,
)

_INTERVAL_LENGTHS: dict[str, timedelta] = {
    "1m": timedelta(minutes=1),
    "5m": timedelta(minutes=5),
    "15m": timedelta(minutes=15),
    "30m": timedelta(minutes=30),
    "1h": timedelta(hours=1),
    "1H": timedelta(hours=1),
    "4h": timedelta(hours=4),
    "4H": timedelta(hours=4),
    "1d": timedelta(days=1),
    "1D": timedelta(days=1),
}


@dataclass
class Violation:
    code: str
    message: str
    detail: dict[str, Any] = field(default_factory=dict)


@dataclass
class GateResult:
    run_dir: str
    passed: bool
    violations: list[Violation]

    def to_dict(self) -> dict[str, Any]:
        return {
            "run_dir": self.run_dir,
            "passed": self.passed,
            "violations": [asdict(v) for v in self.violations],
        }


def check_run(run_dir: Path, policy: ScreeningPolicy = SCREENING) -> GateResult:
    """Run every screening check and collect all violations (fail closed)."""
    run_dir = Path(run_dir)
    violations: list[Violation] = []
    violations.extend(_check_run_status(run_dir))
    violations.extend(_check_data_source(run_dir, policy))
    violations.extend(_check_data_cutoff(run_dir, policy))
    violations.extend(_check_no_short(run_dir, policy))
    violations.extend(_check_costs(run_dir, policy))
    violations.extend(_check_benchmark(run_dir, policy))
    violations.extend(_check_position_adjustment(run_dir, policy))
    violations.extend(_check_dropped_target_adjustments(run_dir))
    violations.extend(_check_fill_price(run_dir, policy))
    return GateResult(
        run_dir=str(run_dir),
        passed=len(violations) == 0,
        violations=violations,
    )


def _check_data_source(
    run_dir: Path, policy: ScreeningPolicy
) -> list[Violation]:
    """Require config frozen_data_manifest path + pin (fail closed)."""
    config_path = run_dir / "config.json"
    try:
        if not config_path.is_file():
            return [
                Violation(
                    code="DATA_SOURCE",
                    message="config.json is missing",
                    detail={"path": str(config_path)},
                )
            ]
        config = json.loads(config_path.read_text(encoding="utf-8"))
        if "frozen_data_manifest" not in config:
            return [
                Violation(
                    code="DATA_SOURCE",
                    message="config.json missing frozen_data_manifest",
                    detail={"path": str(config_path)},
                )
            ]
        declared = config.get("frozen_data_manifest")
        expected = policy.snapshot_manifest
        if declared != expected:
            return [
                Violation(
                    code="DATA_SOURCE",
                    message=(
                        f"frozen_data_manifest={declared!r} does not equal "
                        f"policy.snapshot_manifest={expected!r}"
                    ),
                    detail={
                        "frozen_data_manifest": declared,
                        "expected": expected,
                    },
                )
            ]
        path = Path(str(declared)).expanduser()
        if not path.is_file():
            return [
                Violation(
                    code="DATA_SOURCE",
                    message=f"frozen_data_manifest file is missing: {path}",
                    detail={"path": str(path)},
                )
            ]
        digest = snapshot_manifest_digest(path)
        if digest != policy.snapshot_manifest_sha256:
            return [
                Violation(
                    code="DATA_SOURCE",
                    message=(
                        f"frozen_data_manifest sha256={digest} does not equal "
                        f"policy pin {policy.snapshot_manifest_sha256}"
                    ),
                    detail={
                        "path": str(path),
                        "sha256": digest,
                        "expected_sha256": policy.snapshot_manifest_sha256,
                    },
                )
            ]
        return []
    except Exception as exc:  # noqa: BLE001 — fail closed
        return [
            Violation(
                code="DATA_SOURCE_ERROR",
                message=f"failed to validate frozen_data_manifest: {exc}",
                detail={"path": str(config_path), "error": type(exc).__name__},
            )
        ]


def _check_position_adjustment(
    run_dir: Path, policy: ScreeningPolicy
) -> list[Violation]:
    """Require config.json position_adjustment to match policy (fail closed)."""
    config_path = run_dir / "config.json"
    try:
        if not config_path.is_file():
            return [
                Violation(
                    code="POSITION_ADJUSTMENT",
                    message="config.json is missing",
                    detail={"path": str(config_path)},
                )
            ]
        config = json.loads(config_path.read_text(encoding="utf-8"))
        if "position_adjustment" not in config:
            return [
                Violation(
                    code="POSITION_ADJUSTMENT",
                    message="config.json missing position_adjustment",
                    detail={"path": str(config_path)},
                )
            ]
        value = config.get("position_adjustment")
        expected = policy.position_adjustment
        if value != expected:
            return [
                Violation(
                    code="POSITION_ADJUSTMENT",
                    message=(
                        f"position_adjustment={value!r} does not equal "
                        f"policy value {expected!r}"
                    ),
                    detail={"value": value, "expected": expected},
                )
            ]
        return []
    except Exception as exc:  # noqa: BLE001 — fail closed
        return [
            Violation(
                code="POSITION_ADJUSTMENT_ERROR",
                message=f"failed to read position_adjustment: {exc}",
                detail={"path": str(config_path), "error": type(exc).__name__},
            )
        ]


def _check_dropped_target_adjustments(run_dir: Path) -> list[Violation]:
    """Require metrics.csv dropped_target_adjustment_count == 0 (fail closed)."""
    metrics_path = run_dir / "artifacts" / "metrics.csv"
    try:
        if not metrics_path.is_file():
            return [
                Violation(
                    code="DROPPED_TARGET_ADJUSTMENTS",
                    message="metrics.csv is missing",
                    detail={"path": str(metrics_path)},
                )
            ]
        metrics = pd.read_csv(metrics_path)
        if metrics.empty:
            return [
                Violation(
                    code="DROPPED_TARGET_ADJUSTMENTS",
                    message="metrics.csv is empty",
                    detail={"path": str(metrics_path)},
                )
            ]
        if "dropped_target_adjustment_count" not in metrics.columns:
            return [
                Violation(
                    code="DROPPED_TARGET_ADJUSTMENTS",
                    message="metrics.csv missing dropped_target_adjustment_count",
                    detail={"path": str(metrics_path)},
                )
            ]
        count = int(metrics.iloc[0]["dropped_target_adjustment_count"])
        if count != 0:
            return [
                Violation(
                    code="DROPPED_TARGET_ADJUSTMENTS",
                    message=(
                        f"dropped_target_adjustment_count={count} must be 0 "
                        f"(hold mode must not silently drop same-direction resizes)"
                    ),
                    detail={"dropped_target_adjustment_count": count},
                )
            ]
        return []
    except Exception as exc:  # noqa: BLE001 — fail closed
        return [
            Violation(
                code="DROPPED_TARGET_ADJUSTMENTS_ERROR",
                message=f"failed to read dropped_target_adjustment_count: {exc}",
                detail={"path": str(metrics_path), "error": type(exc).__name__},
            )
        ]


def _equity_unified_last(run_dir: Path) -> tuple[pd.Timestamp | None, list[Violation]]:
    """Return the last equity-curve timestamp, or violations if unreadable."""
    equity_path = run_dir / "artifacts" / "equity.csv"
    try:
        if not equity_path.is_file():
            return None, [
                Violation(
                    code="FILL_PRICE",
                    message="equity.csv is missing (required for unified_last)",
                    detail={"path": str(equity_path)},
                )
            ]
        equity = pd.read_csv(equity_path, index_col=0)
        if equity.empty:
            return None, [
                Violation(
                    code="FILL_PRICE",
                    message="equity.csv is empty",
                    detail={"path": str(equity_path)},
                )
            ]
        idx = _normalize_index_to_naive_utc(
            pd.DatetimeIndex(pd.to_datetime(equity.index))
        )
        return pd.Timestamp(idx[-1]), []
    except Exception as exc:  # noqa: BLE001
        return None, [
            Violation(
                code="FILL_PRICE_ERROR",
                message=f"failed to read equity.csv: {exc}",
                detail={"path": str(equity_path), "error": type(exc).__name__},
            )
        ]


def _check_run_status(run_dir: Path) -> list[Violation]:
    path = run_dir / "state.json"
    try:
        if not path.is_file():
            return [
                Violation(
                    code="RUN_STATUS",
                    message="state.json is missing",
                    detail={"path": str(path)},
                )
            ]
        payload = json.loads(path.read_text(encoding="utf-8"))
        status = payload.get("status")
        if status != "success":
            return [
                Violation(
                    code="RUN_STATUS",
                    message=f'state.json status is {status!r}, expected "success"',
                    detail={"status": status},
                )
            ]
        return []
    except Exception as exc:  # noqa: BLE001 — fail closed
        return [
            Violation(
                code="RUN_STATUS_ERROR",
                message=f"failed to read state.json: {exc}",
                detail={"path": str(path), "error": type(exc).__name__},
            )
        ]


def _normalize_index_to_naive_utc(index: pd.DatetimeIndex) -> pd.DatetimeIndex:
    idx = pd.DatetimeIndex(pd.to_datetime(index, utc=False))
    if idx.tz is not None:
        idx = idx.tz_convert("UTC").tz_localize(None)
    return idx


def _check_data_cutoff(run_dir: Path, policy: ScreeningPolicy) -> list[Violation]:
    violations: list[Violation] = []
    config_path = run_dir / "config.json"
    try:
        if not config_path.is_file():
            return [
                Violation(
                    code="DATA_CUTOFF_ERROR",
                    message="config.json is missing",
                    detail={"path": str(config_path)},
                )
            ]
        config = json.loads(config_path.read_text(encoding="utf-8"))
        interval = config.get("interval")
        if interval not in _INTERVAL_LENGTHS:
            return [
                Violation(
                    code="INTERVAL_UNKNOWN",
                    message=f"unknown or missing interval: {interval!r}",
                    detail={"interval": interval},
                )
            ]
        bar_length = _INTERVAL_LENGTHS[str(interval)]
    except Exception as exc:  # noqa: BLE001
        return [
            Violation(
                code="DATA_CUTOFF_ERROR",
                message=f"failed to read config interval: {exc}",
                detail={"path": str(config_path), "error": type(exc).__name__},
            )
        ]

    artifacts = run_dir / "artifacts"
    ohlcv_files = sorted(artifacts.glob("ohlcv_*.csv")) if artifacts.is_dir() else []
    if not ohlcv_files:
        return [
            Violation(
                code="DATA_CUTOFF",
                message="no artifacts/ohlcv_*.csv files found",
                detail={"artifacts": str(artifacts)},
            )
        ]

    cutoff = policy.cutoff_utc
    for path in ohlcv_files:
        try:
            frame = pd.read_csv(path, index_col=0)
            if frame.empty:
                violations.append(
                    Violation(
                        code="DATA_CUTOFF",
                        message=f"{path.name} has no bars",
                        detail={"path": str(path)},
                    )
                )
                continue
            index = _normalize_index_to_naive_utc(pd.DatetimeIndex(pd.to_datetime(frame.index)))
            max_open = index.max().to_pydatetime()
            max_close = max_open + bar_length
            if max_close > cutoff:
                violations.append(
                    Violation(
                        code="DATA_CUTOFF",
                        message=(
                            f"{path.name} max bar close {max_close.isoformat()} "
                            f"exceeds cutoff {cutoff.isoformat()}"
                        ),
                        detail={
                            "path": str(path),
                            "max_open": max_open.isoformat(),
                            "max_close": max_close.isoformat(),
                            "cutoff_utc": cutoff.isoformat(),
                            "interval": interval,
                        },
                    )
                )
        except Exception as exc:  # noqa: BLE001
            violations.append(
                Violation(
                    code="DATA_CUTOFF_ERROR",
                    message=f"failed to parse {path.name}: {exc}",
                    detail={"path": str(path), "error": type(exc).__name__},
                )
            )
    return violations


def _check_no_short(run_dir: Path, policy: ScreeningPolicy) -> list[Violation]:
    violations: list[Violation] = []
    for name in ("positions.csv", "target_positions.csv"):
        path = run_dir / "artifacts" / name
        try:
            if not path.is_file():
                violations.append(
                    Violation(
                        code="NO_SHORT",
                        message=f"{name} is missing",
                        detail={"path": str(path)},
                    )
                )
                continue
            frame = pd.read_csv(path, index_col=0)
            numeric = frame.select_dtypes(include="number")
            if numeric.empty and frame.shape[1] > 0:
                # Coerce object columns that should be numeric.
                numeric = frame.apply(pd.to_numeric, errors="coerce")
            mask = numeric < -policy.position_tolerance
            if mask.to_numpy().any():
                bad = numeric.where(mask).stack()
                sample = {
                    str(idx): float(val)
                    for idx, val in list(bad.items())[:5]
                }
                violations.append(
                    Violation(
                        code="NO_SHORT",
                        message=f"{name} contains short positions below tolerance",
                        detail={
                            "path": str(path),
                            "tolerance": policy.position_tolerance,
                            "sample": sample,
                        },
                    )
                )
        except Exception as exc:  # noqa: BLE001
            violations.append(
                Violation(
                    code="NO_SHORT_ERROR",
                    message=f"failed to read {name}: {exc}",
                    detail={"path": str(path), "error": type(exc).__name__},
                )
            )
    return violations


def _check_costs(run_dir: Path, policy: ScreeningPolicy) -> list[Violation]:
    violations: list[Violation] = []
    metrics_path = run_dir / "artifacts" / "metrics.csv"
    config_path = run_dir / "config.json"
    try:
        if not metrics_path.is_file():
            violations.append(
                Violation(
                    code="COSTS",
                    message="metrics.csv is missing",
                    detail={"path": str(metrics_path)},
                )
            )
        else:
            metrics = pd.read_csv(metrics_path)
            if metrics.empty:
                violations.append(
                    Violation(
                        code="COSTS",
                        message="metrics.csv is empty",
                        detail={"path": str(metrics_path)},
                    )
                )
            else:
                row = metrics.iloc[0]
                for col in ("crypto_maker_rate", "crypto_taker_rate"):
                    if col not in metrics.columns:
                        violations.append(
                            Violation(
                                code="COSTS",
                                message=f"metrics.csv missing column {col}",
                                detail={"path": str(metrics_path), "column": col},
                            )
                        )
                        continue
                    value = float(row[col])
                    if value != policy.fee_per_side:
                        violations.append(
                            Violation(
                                code="COSTS",
                                message=(
                                    f"{col}={value} does not equal "
                                    f"fee_per_side={policy.fee_per_side}"
                                ),
                                detail={
                                    "column": col,
                                    "value": value,
                                    "fee_per_side": policy.fee_per_side,
                                },
                            )
                        )
    except Exception as exc:  # noqa: BLE001
        violations.append(
            Violation(
                code="COSTS_ERROR",
                message=f"failed to read metrics.csv costs: {exc}",
                detail={"path": str(metrics_path), "error": type(exc).__name__},
            )
        )

    try:
        if not config_path.is_file():
            violations.append(
                Violation(
                    code="COSTS",
                    message="config.json is missing",
                    detail={"path": str(config_path)},
                )
            )
            return violations
        config = json.loads(config_path.read_text(encoding="utf-8"))
        if "slippage" not in config:
            violations.append(
                Violation(
                    code="COSTS",
                    message='config.json missing "slippage" (engine default is 0.0005)',
                    detail={"path": str(config_path)},
                )
            )
        else:
            slippage = float(config["slippage"])
            if slippage != policy.slippage:
                violations.append(
                    Violation(
                        code="COSTS",
                        message=(
                            f"config slippage={slippage} does not equal "
                            f"policy.slippage={policy.slippage}"
                        ),
                        detail={
                            "slippage": slippage,
                            "policy_slippage": policy.slippage,
                        },
                    )
                )
        if "execution_cost_multiplier" in config:
            ecm = float(config["execution_cost_multiplier"])
            if ecm != 1.0:
                violations.append(
                    Violation(
                        code="COSTS",
                        message=f"execution_cost_multiplier={ecm} must be absent or 1",
                        detail={"execution_cost_multiplier": ecm},
                    )
                )
        if "extra_slippage_bps" in config:
            esb = float(config["extra_slippage_bps"])
            if esb != 0.0:
                violations.append(
                    Violation(
                        code="COSTS",
                        message=f"extra_slippage_bps={esb} must be absent or 0",
                        detail={"extra_slippage_bps": esb},
                    )
                )
    except Exception as exc:  # noqa: BLE001
        violations.append(
            Violation(
                code="COSTS_ERROR",
                message=f"failed to read config.json costs: {exc}",
                detail={"path": str(config_path), "error": type(exc).__name__},
            )
        )
    return violations


def _check_benchmark(run_dir: Path, policy: ScreeningPolicy) -> list[Violation]:
    path = run_dir / "artifacts" / "metrics.csv"
    try:
        if not path.is_file():
            return [
                Violation(
                    code="BENCHMARK",
                    message="metrics.csv is missing",
                    detail={"path": str(path)},
                )
            ]
        metrics = pd.read_csv(path)
        if metrics.empty:
            return [
                Violation(
                    code="BENCHMARK",
                    message="metrics.csv is empty",
                    detail={"path": str(path)},
                )
            ]
        row = metrics.iloc[0]
        if "benchmark_kind" not in metrics.columns:
            return [
                Violation(
                    code="BENCHMARK",
                    message="metrics.csv missing column benchmark_kind",
                    detail={"path": str(path)},
                )
            ]
        kind = row["benchmark_kind"]
        ticker = row["benchmark_ticker"] if "benchmark_ticker" in metrics.columns else None
        if pd.isna(ticker):
            ticker = None
        else:
            ticker = str(ticker)
        if kind != "external" or ticker != policy.benchmark:
            return [
                Violation(
                    code="BENCHMARK",
                    message=(
                        f"benchmark_kind={kind!r} ticker={ticker!r}; "
                        f'expected kind="external" ticker={policy.benchmark!r}'
                    ),
                    detail={
                        "benchmark_kind": None if pd.isna(kind) else str(kind),
                        "benchmark_ticker": ticker,
                        "expected_kind": "external",
                        "expected_ticker": policy.benchmark,
                    },
                )
            ]
        return []
    except Exception as exc:  # noqa: BLE001
        return [
            Violation(
                code="BENCHMARK_ERROR",
                message=f"failed to read benchmark metrics: {exc}",
                detail={"path": str(path), "error": type(exc).__name__},
            )
        ]


def _load_ohlcv_map(run_dir: Path) -> dict[str, pd.DataFrame]:
    artifacts = run_dir / "artifacts"
    out: dict[str, pd.DataFrame] = {}
    for path in sorted(artifacts.glob("ohlcv_*.csv")):
        symbol = path.name[len("ohlcv_") : -len(".csv")]
        frame = pd.read_csv(path, index_col=0)
        frame.index = _normalize_index_to_naive_utc(pd.DatetimeIndex(pd.to_datetime(frame.index)))
        if "open" not in frame.columns:
            raise KeyError(f"{path.name} missing open column")
        out[symbol] = frame
    return out


def _normalize_fill_timestamp(ts_raw: Any) -> pd.Timestamp:
    ts = pd.Timestamp(ts_raw)
    if ts.tzinfo is not None:
        return ts.tz_convert("UTC").tz_localize(None)
    return pd.Timestamp(ts.to_pydatetime().replace(tzinfo=None))


def _rel_error(price: float, reference: float) -> float:
    return abs(price - reference) / max(abs(reference), 1e-12)


def _check_fill_price(run_dir: Path, policy: ScreeningPolicy) -> list[Violation]:
    fills_path = run_dir / "artifacts" / "fills.jsonl"
    violations: list[Violation] = []
    try:
        if not fills_path.is_file():
            return [
                Violation(
                    code="FILL_PRICE",
                    message="fills.jsonl is missing",
                    detail={"path": str(fills_path)},
                )
            ]
        ohlcv_map = _load_ohlcv_map(run_dir)
        if not ohlcv_map:
            return [
                Violation(
                    code="FILL_PRICE",
                    message="no ohlcv files available to validate fills",
                    detail={"artifacts": str(run_dir / "artifacts")},
                )
            ]
        unified_last, equity_violations = _equity_unified_last(run_dir)
        if equity_violations:
            return equity_violations
        assert unified_last is not None
        latest_symbol_last = max(frame.index[-1] for frame in ohlcv_map.values())
        if unified_last != latest_symbol_last:
            return [
                Violation(
                    code="FILL_PRICE",
                    message=(
                        f"equity curve last timestamp {unified_last.isoformat()} "
                        f"!= latest symbol last bar {latest_symbol_last.isoformat()}"
                    ),
                    detail={
                        "unified_last": unified_last.isoformat(),
                        "latest_symbol_last": latest_symbol_last.isoformat(),
                    },
                )
            ]

        accepted = set(policy.accepted_fill_reasons)
        with fills_path.open(encoding="utf-8") as handle:
            for line_no, line in enumerate(handle, start=1):
                line = line.strip()
                if not line:
                    continue
                try:
                    fill = json.loads(line)
                    reason = fill.get("reason")
                    if reason not in accepted:
                        violations.append(
                            Violation(
                                code="FILL_REASON_UNKNOWN",
                                message=(
                                    f"fill reason {reason!r} is not in "
                                    f"accepted_fill_reasons={policy.accepted_fill_reasons}"
                                ),
                                detail={
                                    "line": line_no,
                                    "reason": reason,
                                    "accepted_fill_reasons": list(
                                        policy.accepted_fill_reasons
                                    ),
                                },
                            )
                        )
                        continue

                    symbol = fill["symbol"]
                    ts_raw = fill["timestamp"]
                    price = float(fill["execution_price"])
                    ts = _normalize_fill_timestamp(ts_raw)
                    if symbol not in ohlcv_map:
                        violations.append(
                            Violation(
                                code="FILL_PRICE",
                                message=f"fill symbol {symbol!r} has no ohlcv file",
                                detail={"line": line_no, "symbol": symbol},
                            )
                        )
                        continue
                    frame = ohlcv_map[symbol]

                    if reason == "signal":
                        if ts not in frame.index:
                            violations.append(
                                Violation(
                                    code="FILL_PRICE",
                                    message=(
                                        f"fill timestamp {ts.isoformat()} not in "
                                        f"ohlcv index for {symbol}"
                                    ),
                                    detail={
                                        "line": line_no,
                                        "symbol": symbol,
                                        "timestamp": str(ts_raw),
                                        "reason": reason,
                                    },
                                )
                            )
                            continue
                        open_price = float(frame.at[ts, "open"])
                        rel = _rel_error(price, open_price)
                        if rel > policy.price_rel_tolerance:
                            violations.append(
                                Violation(
                                    code="FILL_PRICE",
                                    message=(
                                        f"signal fill execution_price {price} != open "
                                        f"{open_price} for {symbol} at {ts.isoformat()}"
                                    ),
                                    detail={
                                        "line": line_no,
                                        "symbol": symbol,
                                        "timestamp": ts.isoformat(),
                                        "execution_price": price,
                                        "open": open_price,
                                        "rel_error": rel,
                                        "tolerance": policy.price_rel_tolerance,
                                        "reason": reason,
                                    },
                                )
                            )
                        continue

                    # reason == "end_of_backtest"
                    action = fill.get("action")
                    if action != "close":
                        violations.append(
                            Violation(
                                code="FILL_PRICE",
                                message=(
                                    f"end_of_backtest fill action must be 'close', "
                                    f"got {action!r}"
                                ),
                                detail={
                                    "line": line_no,
                                    "symbol": symbol,
                                    "action": action,
                                    "reason": reason,
                                },
                            )
                        )
                        continue
                    if "close" not in frame.columns:
                        violations.append(
                            Violation(
                                code="FILL_PRICE_ERROR",
                                message=(
                                    f"ohlcv for {symbol} missing close column "
                                    f"(required for end_of_backtest)"
                                ),
                                detail={"line": line_no, "symbol": symbol},
                            )
                        )
                        continue
                    last_c = frame.index[-1]
                    if last_c == unified_last:
                        # Symbol ends with the run: fill must be on last_c at close.
                        if ts != last_c:
                            violations.append(
                                Violation(
                                    code="FILL_PRICE",
                                    message=(
                                        f"end_of_backtest fill timestamp "
                                        f"{ts.isoformat()} is not the last ohlcv bar "
                                        f"{last_c.isoformat()} for {symbol}"
                                    ),
                                    detail={
                                        "line": line_no,
                                        "symbol": symbol,
                                        "timestamp": ts.isoformat(),
                                        "last_timestamp": last_c.isoformat(),
                                        "unified_last": unified_last.isoformat(),
                                        "reason": reason,
                                    },
                                )
                            )
                            continue
                        close_price = float(frame.at[last_c, "close"])
                        rel = _rel_error(price, close_price)
                        if rel > policy.price_rel_tolerance:
                            violations.append(
                                Violation(
                                    code="FILL_PRICE",
                                    message=(
                                        f"end_of_backtest fill execution_price {price} "
                                        f"!= close {close_price} for {symbol} at "
                                        f"{ts.isoformat()}"
                                    ),
                                    detail={
                                        "line": line_no,
                                        "symbol": symbol,
                                        "timestamp": ts.isoformat(),
                                        "execution_price": price,
                                        "close": close_price,
                                        "rel_error": rel,
                                        "tolerance": policy.price_rel_tolerance,
                                        "reason": reason,
                                    },
                                )
                            )
                        continue

                    if last_c < unified_last:
                        # Early-ending held symbol: engine closes at unified_last
                        # using the symbol's last available close (last_c).
                        if ts != unified_last:
                            violations.append(
                                Violation(
                                    code="FILL_PRICE",
                                    message=(
                                        f"end_of_backtest early-end fill timestamp "
                                        f"{ts.isoformat()} must equal unified_last "
                                        f"{unified_last.isoformat()} for {symbol}"
                                    ),
                                    detail={
                                        "line": line_no,
                                        "symbol": symbol,
                                        "timestamp": ts.isoformat(),
                                        "last_c": last_c.isoformat(),
                                        "unified_last": unified_last.isoformat(),
                                        "reason": reason,
                                    },
                                )
                            )
                            continue
                        close_price = float(frame.at[last_c, "close"])
                        rel = _rel_error(price, close_price)
                        if rel > policy.price_rel_tolerance:
                            violations.append(
                                Violation(
                                    code="FILL_PRICE",
                                    message=(
                                        f"end_of_backtest early-end fill "
                                        f"execution_price {price} != last close "
                                        f"{close_price} for {symbol} at "
                                        f"{last_c.isoformat()}"
                                    ),
                                    detail={
                                        "line": line_no,
                                        "symbol": symbol,
                                        "timestamp": ts.isoformat(),
                                        "last_c": last_c.isoformat(),
                                        "unified_last": unified_last.isoformat(),
                                        "execution_price": price,
                                        "close": close_price,
                                        "rel_error": rel,
                                        "tolerance": policy.price_rel_tolerance,
                                        "reason": reason,
                                    },
                                )
                            )
                        continue

                    violations.append(
                        Violation(
                            code="FILL_PRICE",
                            message=(
                                f"end_of_backtest for {symbol}: last_c "
                                f"{last_c.isoformat()} is after unified_last "
                                f"{unified_last.isoformat()}"
                            ),
                            detail={
                                "line": line_no,
                                "symbol": symbol,
                                "last_c": last_c.isoformat(),
                                "unified_last": unified_last.isoformat(),
                                "reason": reason,
                            },
                        )
                    )
                except Exception as exc:  # noqa: BLE001
                    violations.append(
                        Violation(
                            code="FILL_PRICE_ERROR",
                            message=f"failed to validate fill on line {line_no}: {exc}",
                            detail={"line": line_no, "error": type(exc).__name__},
                        )
                    )
        return violations
    except Exception as exc:  # noqa: BLE001
        return [
            Violation(
                code="FILL_PRICE_ERROR",
                message=f"failed to read fills.jsonl: {exc}",
                detail={"path": str(fills_path), "error": type(exc).__name__},
            )
        ]


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if len(args) != 1:
        print(
            "usage: python -m lab.screening.gate <run_dir>",
            file=sys.stderr,
        )
        return 2
    run_dir = Path(args[0])
    if not run_dir.exists():
        print(
            json.dumps(
                {
                    "run_dir": str(run_dir),
                    "passed": False,
                    "violations": [
                        {
                            "code": "RUN_DIR_MISSING",
                            "message": f"run_dir does not exist: {run_dir}",
                            "detail": {},
                        }
                    ],
                },
                indent=2,
                sort_keys=False,
            )
        )
        return 2
    result = check_run(run_dir)
    print(json.dumps(result.to_dict(), indent=2, sort_keys=False))
    return 0 if result.passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
