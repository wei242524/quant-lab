"""Screening scorecard: gate + Sharpe edge + trade count → PASS/REJECT/VOID."""

from __future__ import annotations

import json
import sys
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

from lab.screening.gate import check_run
from lab.screening.policy import SCREENING, ScreeningPolicy, resolve_idea

_DEGENERATE_DISPERSION_ATOL = 1e-12

# How metrics.csv stores each cross-checked field (engine → CSV).
# total_return: full float, no round — metrics.py:830
_METRIC_TOTAL_RETURN_DECIMALS: int | None = None
# sharpe: full float, no round — metrics.py:833
_METRIC_SHARPE_DECIMALS: int | None = None
# benchmark_return: round(..., 6) in metrics.py:842; external path also
# overwrites with round(..., 6) in engines/base.py:1167-1168
_METRIC_BENCHMARK_RETURN_DECIMALS: int = 6

# Relative tolerance for full-precision metric cross-checks.
_FULL_PRECISION_REL_TOL = 1e-6
# Absolute slack added to half-ULP checks for float noise around rounded values.
_ROUNDED_ABS_EPS = 1e-12


@dataclass
class Scorecard:
    run_dir: str
    idea: str
    verdict: str
    reasons: list[str]
    strategy: dict[str, float | None]
    benchmark: dict[str, float | None]
    round_trips: int | None
    years: float | None
    t_stat: float | None
    trials_for_idea: int
    trials_research_total: int
    trials_test_total: int
    repo_dirty: bool
    gate: dict[str, Any] = field(default_factory=dict)
    # Engine metrics (artifacts/metrics.csv); shown even when not a VOID reason.
    dropped_target_adjustments: int | None = None
    unfilled_plan_rejections: int | None = None
    # end_of_backtest fills whose symbol last bar is before equity unified_last.
    ended_early_closes: int | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _metrics_scalar_int(metrics_row: Any, column: str) -> int | None:
    """Read an int from a metrics.csv row; missing/invalid -> None."""
    try:
        if column not in metrics_row.index:
            return None
        value = metrics_row[column]
        if value is None or (isinstance(value, float) and pd.isna(value)):
            return None
        return int(value)
    except (TypeError, ValueError, AttributeError):
        return None


def _read_adjustment_scorecard_fields(
    run_dir: Path,
) -> tuple[int | None, int | None, int | None]:
    """Return (dropped_target_adjustments, unfilled_plan_rejections, ended_early_closes)."""
    from lab.screening.gate import _equity_unified_last, _load_ohlcv_map

    dropped: int | None = None
    unfilled: int | None = None
    ended_early: int | None = None

    metrics_path = run_dir / "artifacts" / "metrics.csv"
    try:
        if metrics_path.is_file():
            metrics = pd.read_csv(metrics_path)
            if not metrics.empty:
                row = metrics.iloc[0]
                # Engine flat count (base.py ~1216); scorecard name omits _count.
                dropped = _metrics_scalar_int(row, "dropped_target_adjustment_count")
                unfilled = _metrics_scalar_int(row, "unfilled_plan_rejections")
    except (OSError, ValueError, TypeError):
        dropped = None
        unfilled = None

    try:
        unified_last, equity_violations = _equity_unified_last(run_dir)
        if equity_violations or unified_last is None:
            return dropped, unfilled, None
        ohlcv_map = _load_ohlcv_map(run_dir)
        fills_path = run_dir / "artifacts" / "fills.jsonl"
        if not fills_path.is_file():
            return dropped, unfilled, None
        count = 0
        with fills_path.open(encoding="utf-8") as handle:
            for line in handle:
                line = line.strip()
                if not line:
                    continue
                fill = json.loads(line)
                if fill.get("reason") != "end_of_backtest":
                    continue
                symbol = str(fill.get("symbol", ""))
                frame = ohlcv_map.get(symbol)
                if frame is None or frame.empty:
                    return dropped, unfilled, None
                last_c = frame.index[-1]
                if last_c < unified_last:
                    count += 1
        ended_early = count
    except (OSError, ValueError, TypeError, KeyError, json.JSONDecodeError):
        ended_early = None

    return dropped, unfilled, ended_early


def compute_equity_stats(
    equity: pd.Series,
    initial_cash: float,
    bars_per_year: int,
) -> dict[str, float]:
    """Strategy/benchmark stats from one equity series (engine-compatible Sharpe).

    Matches ``backtest.metrics.calc_metrics``: period returns seeded with
    ``initial_cash``, risk-free rate 0, annualisation ``mean/std * sqrt(bpy)``,
    drawdown peak clipped to ``initial_cash``.
    """
    if len(equity) == 0:
        raise ValueError("equity series is empty")
    if bars_per_year <= 0:
        raise ValueError(f"bars_per_year must be positive, got {bars_per_year}")

    ret = equity.pct_change(fill_method=None)
    if np.isfinite(initial_cash) and initial_cash > 0:
        ret.iloc[0] = float(equity.iloc[0]) / float(initial_cash) - 1.0
    ret = ret.fillna(0.0)
    returns_finite = bool(np.isfinite(ret.to_numpy(dtype=float, copy=False)).all())

    total_return = float(equity.iloc[-1]) / float(initial_cash) - 1.0
    port_mean = float(ret.mean())
    vol = float(ret.std()) if len(ret) > 1 and returns_finite else 0.0
    sharpe = (
        float(port_mean / vol * np.sqrt(bars_per_year))
        if returns_finite and vol > _DEGENERATE_DISPERSION_ATOL
        else 0.0
    )
    if not np.isfinite(sharpe):
        sharpe = 0.0

    peak = equity.cummax().clip(lower=float(initial_cash))
    dd = (equity - peak) / peak.replace(0, 1)
    max_drawdown = float(dd.min())

    years = float(len(equity)) / float(bars_per_year)
    return {
        "total_return": total_return,
        "sharpe": sharpe,
        "max_drawdown": max_drawdown,
        "years": years,
    }


def count_round_trips(
    trades: pd.DataFrame,
    evaluation_start: datetime,
) -> int:
    """Count completed entry→exit cycles with both legs on/after evaluation_start.

    ``trades.csv`` is written as paired entry/exit rows per ``TradeRecord``
    (``agent/backtest/engines/base.py`` ~2492-2541). The terminal
    ``end_of_backtest`` close is an exit row and counts.
    """
    if trades.empty:
        return 0
    required = {"timestamp", "code", "event"}
    missing = required - set(trades.columns)
    if missing:
        raise ValueError(f"trades.csv missing columns: {sorted(missing)}")

    frame = trades.copy()
    frame["timestamp"] = pd.to_datetime(frame["timestamp"], utc=False)
    if getattr(frame["timestamp"].dt, "tz", None) is not None:
        frame["timestamp"] = frame["timestamp"].dt.tz_convert("UTC").dt.tz_localize(None)

    boundary = pd.Timestamp(evaluation_start)
    if boundary.tzinfo is not None:
        boundary = boundary.tz_convert("UTC").tz_localize(None)

    total = 0
    for _, group in frame.groupby("code", sort=False):
        open_ts: pd.Timestamp | None = None
        for row in group.sort_values("timestamp").itertuples(index=False):
            event = getattr(row, "event")
            ts = pd.Timestamp(getattr(row, "timestamp"))
            if event == "entry":
                open_ts = ts
            elif event == "exit" and open_ts is not None:
                if open_ts >= boundary and ts >= boundary:
                    total += 1
                open_ts = None
    return total


def _empty_side() -> dict[str, float | None]:
    return {"total_return": None, "sharpe": None, "max_drawdown": None}


def _trial_counts(
    idea: str, runs_dir: Path | None = None
) -> tuple[int, int, int]:
    """Return ``(trials_for_idea, trials_research_total, trials_test_total)``."""
    from lab.screening.trials import count_trials, count_trials_by_kind

    for_idea = count_trials(idea, runs_dir=runs_dir)
    research, test = count_trials_by_kind(runs_dir=runs_dir)
    return for_idea, research, test


def _rel_diff(a: float, b: float) -> float:
    return abs(a - b) / max(abs(b), 1e-12)


def _matches_stored(ours: float, stored: float, decimals: int | None) -> bool:
    """Compare a recomputed metric to the value persisted in metrics.csv."""
    if decimals is None:
        return _rel_diff(ours, stored) <= _FULL_PRECISION_REL_TOL
    # Rounded storage: accept values inside half a unit in the last place.
    return abs(ours - stored) <= 0.5 * (10 ** (-decimals)) + _ROUNDED_ABS_EPS


def score_run(run_dir: Path, policy: ScreeningPolicy = SCREENING) -> Scorecard:
    """Build a fail-closed screening scorecard for one lab run directory."""
    run_dir = Path(run_dir)
    idea = resolve_idea(None)
    repo_dirty = False
    gate_dict: dict[str, Any] = {}
    strategy = _empty_side()
    benchmark = _empty_side()
    round_trips: int | None = None
    years: float | None = None
    t_stat: float | None = None

    dropped_adj: int | None = None
    unfilled_rej: int | None = None
    ended_early: int | None = None

    try:
        meta_path = run_dir / "lab_meta.json"
        if not meta_path.is_file():
            for_idea, research_n, test_n = _trial_counts(idea)
            return Scorecard(
                run_dir=str(run_dir),
                idea=idea,
                verdict="VOID",
                reasons=["NOT_LAB_RUN"],
                strategy=strategy,
                benchmark=benchmark,
                round_trips=None,
                years=None,
                t_stat=None,
                trials_for_idea=for_idea,
                trials_research_total=research_n,
                trials_test_total=test_n,
                repo_dirty=False,
                gate={},
            )

        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        idea = resolve_idea(meta.get("idea"))
        repo_dirty = bool(meta.get("repo_dirty", False))

        dropped_adj, unfilled_rej, ended_early = _read_adjustment_scorecard_fields(
            run_dir
        )

        gate = check_run(run_dir, policy)
        gate_dict = gate.to_dict()
        if not gate.passed:
            for_idea, research_n, test_n = _trial_counts(idea)
            return Scorecard(
                run_dir=str(run_dir),
                idea=idea,
                verdict="VOID",
                reasons=[v.code for v in gate.violations],
                strategy=strategy,
                benchmark=benchmark,
                round_trips=None,
                years=None,
                t_stat=None,
                trials_for_idea=for_idea,
                trials_research_total=research_n,
                trials_test_total=test_n,
                repo_dirty=repo_dirty,
                gate=gate_dict,
                dropped_target_adjustments=dropped_adj,
                unfilled_plan_rejections=unfilled_rej,
                ended_early_closes=ended_early,
            )

        config = json.loads((run_dir / "config.json").read_text(encoding="utf-8"))
        initial_cash = float(config.get("initial_cash", policy.initial_cash))
        interval = str(config.get("interval", policy.interval))
        source = str(config.get("source", policy.source))
        from backtest.metrics import calc_bars_per_year

        bars_per_year = int(calc_bars_per_year(interval, source))

        metrics = pd.read_csv(run_dir / "artifacts" / "metrics.csv")
        if metrics.empty:
            raise ValueError("metrics.csv is empty")
        metrics_row = metrics.iloc[0]
        if "sharpe" not in metrics.columns:
            raise ValueError("metrics.csv missing sharpe column")

        # metrics.csv has strategy sharpe/total_return/max_drawdown and
        # benchmark_return only — no benchmark Sharpe/max_drawdown — so both
        # sides are computed from equity.csv with one function. For an external
        # benchmark, metrics.benchmark_return is
        # external_equity.iloc[-1] - 1 over the same evaluation ``dates`` used
        # to build bench_equity = initial_capital * external_equity
        # (engines/base.py ~1069-1145, 1159-1168).
        equity_df = pd.read_csv(
            run_dir / "artifacts" / "equity.csv",
            index_col=0,
            parse_dates=True,
        )
        if "equity" not in equity_df.columns or "benchmark_equity" not in equity_df.columns:
            raise ValueError("equity.csv must contain equity and benchmark_equity")

        strat_stats = compute_equity_stats(equity_df["equity"], initial_cash, bars_per_year)
        bench_stats = compute_equity_stats(
            equity_df["benchmark_equity"], initial_cash, bars_per_year
        )
        strategy = {
            "total_return": strat_stats["total_return"],
            "sharpe": strat_stats["sharpe"],
            "max_drawdown": strat_stats["max_drawdown"],
        }
        benchmark = {
            "total_return": bench_stats["total_return"],
            "sharpe": bench_stats["sharpe"],
            "max_drawdown": bench_stats["max_drawdown"],
        }

        mismatch_reasons: list[str] = []
        if "total_return" not in metrics.columns or not _matches_stored(
            strat_stats["total_return"],
            float(metrics_row["total_return"]),
            _METRIC_TOTAL_RETURN_DECIMALS,
        ):
            mismatch_reasons.append("STRATEGY_MISMATCH")
        if "benchmark_return" not in metrics.columns or not _matches_stored(
            bench_stats["total_return"],
            float(metrics_row["benchmark_return"]),
            _METRIC_BENCHMARK_RETURN_DECIMALS,
        ):
            mismatch_reasons.append("BENCHMARK_MISMATCH")
        if not _matches_stored(
            strat_stats["sharpe"],
            float(metrics_row["sharpe"]),
            _METRIC_SHARPE_DECIMALS,
        ):
            mismatch_reasons.append("SHARPE_MISMATCH")
        if mismatch_reasons:
            for_idea, research_n, test_n = _trial_counts(idea)
            return Scorecard(
                run_dir=str(run_dir),
                idea=idea,
                verdict="VOID",
                reasons=mismatch_reasons,
                strategy=strategy,
                benchmark=benchmark,
                round_trips=None,
                years=strat_stats["years"],
                t_stat=None,
                trials_for_idea=for_idea,
                trials_research_total=research_n,
                trials_test_total=test_n,
                repo_dirty=repo_dirty,
                gate=gate_dict,
                dropped_target_adjustments=dropped_adj,
                unfilled_plan_rejections=unfilled_rej,
                ended_early_closes=ended_early,
            )
        years = strat_stats["years"]
        t_stat = float(strategy["sharpe"] * np.sqrt(years)) if years > 0 else 0.0

        eval_raw = (
            meta.get("evaluation_start_date")
            or config.get("evaluation_start_date")
            or policy.default_evaluation_start_date
        )
        evaluation_start = datetime.fromisoformat(str(eval_raw))
        trades = pd.read_csv(run_dir / "artifacts" / "trades.csv")
        round_trips = count_round_trips(trades, evaluation_start)

        reasons: list[str] = []
        if strategy["sharpe"] is None or benchmark["sharpe"] is None:
            reasons.append("SHARPE_NOT_ABOVE_BENCHMARK")
        elif not (strategy["sharpe"] > benchmark["sharpe"]):
            reasons.append("SHARPE_NOT_ABOVE_BENCHMARK")
        if round_trips < policy.min_round_trips:
            reasons.append("TOO_FEW_TRADES")

        verdict = "REJECT" if reasons else "PASS"
        for_idea, research_n, test_n = _trial_counts(idea)
        return Scorecard(
            run_dir=str(run_dir),
            idea=idea,
            verdict=verdict,
            reasons=reasons,
            strategy=strategy,
            benchmark=benchmark,
            round_trips=round_trips,
            years=years,
            t_stat=t_stat,
            trials_for_idea=for_idea,
            trials_research_total=research_n,
            trials_test_total=test_n,
            repo_dirty=repo_dirty,
            gate=gate_dict,
            dropped_target_adjustments=dropped_adj,
            unfilled_plan_rejections=unfilled_rej,
            ended_early_closes=ended_early,
        )
    except Exception as exc:  # noqa: BLE001 — fail closed
        for_idea, research_n, test_n = _trial_counts(idea)
        return Scorecard(
            run_dir=str(run_dir),
            idea=idea,
            verdict="VOID",
            reasons=["SCORECARD_ERROR"],
            strategy=strategy,
            benchmark=benchmark,
            round_trips=round_trips,
            years=years,
            t_stat=t_stat,
            trials_for_idea=for_idea,
            trials_research_total=research_n,
            trials_test_total=test_n,
            repo_dirty=repo_dirty,
            gate={**gate_dict, "scorecard_error": f"{type(exc).__name__}: {exc}"},
            dropped_target_adjustments=dropped_adj,
            unfilled_plan_rejections=unfilled_rej,
            ended_early_closes=ended_early,
        )


def verdict_exit_code(verdict: str) -> int:
    if verdict == "PASS":
        return 0
    if verdict == "REJECT":
        return 3
    return 1


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if len(args) != 1:
        print("usage: python -m lab.screening.scorecard <run_dir>", file=sys.stderr)
        return 2
    run_dir = Path(args[0]).expanduser()
    if not run_dir.exists():
        print(json.dumps({"error": f"run_dir does not exist: {run_dir}"}))
        return 2
    card = score_run(run_dir)
    print(json.dumps(card.to_dict(), indent=2, ensure_ascii=False))
    return verdict_exit_code(card.verdict)


if __name__ == "__main__":
    raise SystemExit(main())
