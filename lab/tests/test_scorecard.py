"""Tests for lab.screening.scorecard."""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from lab.screening.policy import SCREENING
from lab.screening.scorecard import (
    compute_equity_stats,
    count_round_trips,
    score_run,
)


def _write_lab_meta(
    run_dir: Path,
    *,
    idea: str = "demo",
    evaluation_start_date: str = "2018-01-01",
    repo_dirty: bool = False,
    kind: str | None = "research",
) -> None:
    run_dir.mkdir(parents=True, exist_ok=True)
    payload: dict = {
        "idea": idea,
        "evaluation_start_date": evaluation_start_date,
        "repo_dirty": repo_dirty,
        "created_at_utc": "2026-01-01T00:00:00Z",
        "strategy_sha256": "abc",
    }
    if kind is not None:
        payload["kind"] = kind
    (run_dir / "lab_meta.json").write_text(
        json.dumps(payload),
        encoding="utf-8",
    )


def _write_config(run_dir: Path) -> None:
    (run_dir / "config.json").write_text(
        json.dumps(
            {
                "source": SCREENING.source,
                "codes": ["BTC-USDT"],
                "start_date": "2017-10-10",
                "end_date": "2022-12-30",
                "evaluation_start_date": "2018-01-01",
                "interval": "1D",
                "initial_cash": 1_000_000,
                "maker_rate": 0.005,
                "taker_rate": 0.005,
                "commission": 0.005,
                "slippage": 0.0,
                "benchmark": "BTC-USDT",
                "position_adjustment": "hold",
                "frozen_data_manifest": SCREENING.snapshot_manifest,
            }
        ),
        encoding="utf-8",
    )


def _write_gate_ok_files(run_dir: Path, equity: pd.DataFrame, trades: pd.DataFrame) -> None:
    """Write artifacts that pass the gate and feed the scorecard."""
    from lab.screening.scorecard import compute_equity_stats

    artifacts = run_dir / "artifacts"
    artifacts.mkdir(parents=True, exist_ok=True)
    (run_dir / "state.json").write_text(json.dumps({"status": "success"}), encoding="utf-8")
    _write_config(run_dir)

    ohlcv = pd.DataFrame(
        {
            "open": equity["equity"].to_numpy(),
            "high": equity["equity"].to_numpy() + 1,
            "low": equity["equity"].to_numpy() - 1,
            "close": equity["equity"].to_numpy(),
            "volume": np.ones(len(equity)),
        },
        index=equity.index,
    )
    ohlcv.index.name = "trade_date"
    ohlcv.to_csv(artifacts / "ohlcv_BTC-USDT.csv")

    pos = pd.DataFrame({"BTC-USDT": np.ones(len(equity))}, index=equity.index)
    pos.index.name = "timestamp"
    pos.to_csv(artifacts / "positions.csv")
    pos.to_csv(artifacts / "target_positions.csv")

    stats = compute_equity_stats(equity["equity"], 1_000_000.0, 365)
    bench_stats = compute_equity_stats(equity["benchmark_equity"], 1_000_000.0, 365)
    pd.DataFrame(
        [
            {
                "total_return": stats["total_return"],
                "sharpe": stats["sharpe"],
                "max_drawdown": stats["max_drawdown"],
                "benchmark_return": bench_stats["total_return"],
                "crypto_maker_rate": 0.005,
                "crypto_taker_rate": 0.005,
                "benchmark_kind": "external",
                "benchmark_ticker": "BTC-USDT",
                "benchmark_label": "BTC-USDT",
                "dropped_target_adjustment_count": 0,
                "unfilled_plan_rejections": 0,
            }
        ]
    ).to_csv(artifacts / "metrics.csv", index=False)

    equity.index.name = "timestamp"
    equity.to_csv(artifacts / "equity.csv")
    trades.to_csv(artifacts / "trades.csv", index=False)

    last_ts = equity.index[-1]
    fill = {
        "symbol": "BTC-USDT",
        "timestamp": pd.Timestamp(last_ts).isoformat(),
        "bar_idx": len(equity) - 1,
        "action": "open",
        "signed_quantity": 1.0,
        "notional": float(equity["equity"].iloc[-1]),
        "execution_price": float(equity["equity"].iloc[-1]),
        "fee": 0.0,
        "margin": float(equity["equity"].iloc[-1]),
        "reason": "signal",
        "holding_bars": None,
    }
    # Align fill price with ohlcv open (= equity value we used as open).
    (artifacts / "fills.jsonl").write_text(json.dumps(fill) + "\n", encoding="utf-8")


def _growing_vs_flat(n: int = 40) -> pd.DataFrame:
    idx = pd.date_range("2018-01-01 16:00:00", periods=n, freq="D")
    # Varying positive drift so std is non-degenerate; flat benchmark Sharpe = 0.
    rng = np.random.default_rng(0)
    rets = 0.002 + 0.01 * rng.standard_normal(n)
    strat = 1_000_000 * np.cumprod(1.0 + rets)
    bench = np.full(n, 1_000_000.0)
    return pd.DataFrame({"equity": strat, "benchmark_equity": bench}, index=idx)


def _many_trades(n_trips: int, start: str = "2018-01-02") -> pd.DataFrame:
    rows = []
    t0 = pd.Timestamp(f"{start} 16:00:00")
    for i in range(n_trips):
        entry = t0 + pd.to_timedelta(2 * i, unit="D")
        exit_ = entry + pd.to_timedelta(1, unit="D")
        rows.append(
            {
                "timestamp": entry.isoformat(),
                "code": "BTC-USDT",
                "side": "buy",
                "price": 100.0,
                "qty": 1.0,
                "reason": "signal",
                "pnl": 0.0,
                "holding_days": 0,
                "holding_bars": 0.0,
                "return_pct": 0.0,
                "event": "entry",
            }
        )
        rows.append(
            {
                "timestamp": exit_.isoformat(),
                "code": "BTC-USDT",
                "side": "sell",
                "price": 101.0,
                "qty": 1.0,
                "reason": "end_of_backtest" if i == n_trips - 1 else "signal",
                "pnl": 1.0,
                "holding_days": 1,
                "holding_bars": 1.0,
                "return_pct": 1.0,
                "event": "exit",
            }
        )
    return pd.DataFrame(rows)


def test_pass_case(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("lab.screening.scorecard._trial_counts", lambda idea, runs_dir=None: (1, 1, 0))
    run_dir = tmp_path / "run"
    _write_lab_meta(run_dir, idea="ma-cross", kind="test")
    _write_gate_ok_files(run_dir, _growing_vs_flat(), _many_trades(12))
    card = score_run(run_dir)
    assert card.verdict == "PASS"
    assert card.reasons == []
    assert card.round_trips == 12
    assert card.strategy["sharpe"] > card.benchmark["sharpe"]


def test_reject_sharpe_not_above(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("lab.screening.scorecard._trial_counts", lambda idea, runs_dir=None: (1, 1, 0))
    run_dir = tmp_path / "run"
    _write_lab_meta(run_dir)
    eq = _growing_vs_flat()
    # Swap: benchmark grows, strategy flat.
    eq = eq.rename(columns={"equity": "benchmark_equity", "benchmark_equity": "equity"})
    _write_gate_ok_files(run_dir, eq, _many_trades(12))
    card = score_run(run_dir)
    assert card.verdict == "REJECT"
    assert card.reasons == ["SHARPE_NOT_ABOVE_BENCHMARK"]


def test_reject_too_few_trades(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("lab.screening.scorecard._trial_counts", lambda idea, runs_dir=None: (1, 1, 0))
    run_dir = tmp_path / "run"
    _write_lab_meta(run_dir)
    _write_gate_ok_files(run_dir, _growing_vs_flat(), _many_trades(3))
    card = score_run(run_dir)
    assert card.verdict == "REJECT"
    assert card.reasons == ["TOO_FEW_TRADES"]


def test_reject_both_reasons(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("lab.screening.scorecard._trial_counts", lambda idea, runs_dir=None: (1, 1, 0))
    run_dir = tmp_path / "run"
    _write_lab_meta(run_dir)
    eq = _growing_vs_flat()
    eq = eq.rename(columns={"equity": "benchmark_equity", "benchmark_equity": "equity"})
    _write_gate_ok_files(run_dir, eq, _many_trades(2))
    card = score_run(run_dir)
    assert card.verdict == "REJECT"
    assert card.reasons == ["SHARPE_NOT_ABOVE_BENCHMARK", "TOO_FEW_TRADES"]


def test_gate_failure_void(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("lab.screening.scorecard._trial_counts", lambda idea, runs_dir=None: (0, 0, 1))
    run_dir = tmp_path / "run"
    _write_lab_meta(run_dir)
    (run_dir / "state.json").write_text(json.dumps({"status": "failed"}), encoding="utf-8")
    _write_config(run_dir)
    card = score_run(run_dir)
    assert card.verdict == "VOID"
    assert "RUN_STATUS" in card.reasons


def test_missing_lab_meta_void(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("lab.screening.scorecard._trial_counts", lambda idea, runs_dir=None: (0, 0, 0))
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    card = score_run(run_dir)
    assert card.verdict == "VOID"
    assert card.reasons == ["NOT_LAB_RUN"]
    assert card.idea == "unlabeled"


def test_strategy_total_return_mismatch_void(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("lab.screening.scorecard._trial_counts", lambda idea, runs_dir=None: (1, 1, 0))
    run_dir = tmp_path / "run"
    _write_lab_meta(run_dir)
    _write_gate_ok_files(run_dir, _growing_vs_flat(), _many_trades(12))
    metrics = pd.read_csv(run_dir / "artifacts" / "metrics.csv")
    metrics.loc[0, "total_return"] = float(metrics.loc[0, "total_return"]) + 0.5
    metrics.to_csv(run_dir / "artifacts" / "metrics.csv", index=False)
    card = score_run(run_dir)
    assert card.verdict == "VOID"
    assert "STRATEGY_MISMATCH" in card.reasons


def test_benchmark_return_within_half_ulp_passes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("lab.screening.scorecard._trial_counts", lambda idea, runs_dir=None: (1, 1, 0))
    run_dir = tmp_path / "run"
    _write_lab_meta(run_dir)
    eq = _growing_vs_flat()
    # Force a full-precision bench total that rounds to 6 decimals like the engine.
    eq["benchmark_equity"] = np.linspace(1_000_000.0, 1_000_000.0 * (1.0 + 0.2602904097937362), len(eq))
    _write_gate_ok_files(run_dir, eq, _many_trades(12))
    metrics = pd.read_csv(run_dir / "artifacts" / "metrics.csv")
    # Engine stores round(benchmark_return, 6); equity keeps full precision.
    metrics.loc[0, "benchmark_return"] = round(0.2602904097937362, 6)
    metrics.to_csv(run_dir / "artifacts" / "metrics.csv", index=False)
    # Recompute path: patch equity last point so ours is the unrounded value.
    equity = pd.read_csv(run_dir / "artifacts" / "equity.csv", index_col=0, parse_dates=True)
    equity.iloc[-1, equity.columns.get_loc("benchmark_equity")] = 1_000_000.0 * (
        1.0 + 0.2602904097937362
    )
    equity.to_csv(run_dir / "artifacts" / "equity.csv")
    card = score_run(run_dir)
    assert "BENCHMARK_MISMATCH" not in card.reasons
    assert card.verdict in {"PASS", "REJECT"}


def test_benchmark_return_beyond_half_ulp_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("lab.screening.scorecard._trial_counts", lambda idea, runs_dir=None: (1, 1, 0))
    run_dir = tmp_path / "run"
    _write_lab_meta(run_dir)
    _write_gate_ok_files(run_dir, _growing_vs_flat(), _many_trades(12))
    metrics = pd.read_csv(run_dir / "artifacts" / "metrics.csv")
    # Stored as if rounded to 6 decimals; ours differs by more than 0.5e-6.
    metrics.loc[0, "benchmark_return"] = 0.260290
    metrics.to_csv(run_dir / "artifacts" / "metrics.csv", index=False)
    equity = pd.read_csv(run_dir / "artifacts" / "equity.csv", index_col=0, parse_dates=True)
    equity.iloc[-1, equity.columns.get_loc("benchmark_equity")] = 1_000_000.0 * (1.0 + 0.260300)
    equity.to_csv(run_dir / "artifacts" / "equity.csv")
    card = score_run(run_dir)
    assert card.verdict == "VOID"
    assert "BENCHMARK_MISMATCH" in card.reasons


def test_corrupt_metrics_void(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("lab.screening.scorecard._trial_counts", lambda idea, runs_dir=None: (1, 1, 0))
    run_dir = tmp_path / "run"
    _write_lab_meta(run_dir)
    _write_gate_ok_files(run_dir, _growing_vs_flat(), _many_trades(12))
    # Keep equity timestamps so the gate's unified_last check still passes;
    # drop benchmark_equity so scorecard fails closed after the gate.
    equity = pd.read_csv(
        run_dir / "artifacts" / "equity.csv", index_col=0, parse_dates=True
    )
    equity[["equity"]].to_csv(run_dir / "artifacts" / "equity.csv")
    card = score_run(run_dir)
    assert card.verdict == "VOID"
    assert card.reasons == ["SCORECARD_ERROR"]


def test_compute_equity_stats_constant_and_hand() -> None:
    idx = pd.date_range("2020-01-01", periods=5, freq="D")
    constant = pd.Series([100.0, 100.0, 100.0, 100.0, 100.0], index=idx)
    stats = compute_equity_stats(constant, initial_cash=100.0, bars_per_year=365)
    assert stats["sharpe"] == 0.0
    assert stats["total_return"] == 0.0

    # Hand series: cash 100 → 110 → 100 → 120; bpy=1
    hand = pd.Series([110.0, 100.0, 120.0], index=idx[:3])
    stats2 = compute_equity_stats(hand, initial_cash=100.0, bars_per_year=1)
    rets = np.array([0.10, 100.0 / 110.0 - 1.0, 120.0 / 100.0 - 1.0])
    expected_sharpe = float(rets.mean() / rets.std(ddof=1) * np.sqrt(1))
    assert stats2["total_return"] == pytest.approx(0.20)
    assert stats2["sharpe"] == pytest.approx(expected_sharpe)


def test_round_trips_include_eob_exclude_pre_eval() -> None:
    rows = [
        # Before evaluation window — ignored
        {
            "timestamp": "2017-12-01T16:00:00",
            "code": "BTC-USDT",
            "event": "entry",
            "side": "buy",
            "price": 1,
            "qty": 1,
            "reason": "signal",
            "pnl": 0,
            "holding_days": 0,
            "holding_bars": 0,
            "return_pct": 0,
        },
        {
            "timestamp": "2017-12-10T16:00:00",
            "code": "BTC-USDT",
            "event": "exit",
            "side": "sell",
            "price": 1,
            "qty": 1,
            "reason": "signal",
            "pnl": 0,
            "holding_days": 0,
            "holding_bars": 0,
            "return_pct": 0,
        },
        # Inside window
        {
            "timestamp": "2018-01-02T16:00:00",
            "code": "BTC-USDT",
            "event": "entry",
            "side": "buy",
            "price": 1,
            "qty": 1,
            "reason": "signal",
            "pnl": 0,
            "holding_days": 0,
            "holding_bars": 0,
            "return_pct": 0,
        },
        {
            "timestamp": "2018-01-05T16:00:00",
            "code": "BTC-USDT",
            "event": "exit",
            "side": "sell",
            "price": 1,
            "qty": 1,
            "reason": "signal",
            "pnl": 0,
            "holding_days": 0,
            "holding_bars": 0,
            "return_pct": 0,
        },
        {
            "timestamp": "2018-02-01T16:00:00",
            "code": "BTC-USDT",
            "event": "entry",
            "side": "buy",
            "price": 1,
            "qty": 1,
            "reason": "signal",
            "pnl": 0,
            "holding_days": 0,
            "holding_bars": 0,
            "return_pct": 0,
        },
        {
            "timestamp": "2018-02-10T16:00:00",
            "code": "BTC-USDT",
            "event": "exit",
            "side": "sell",
            "price": 1,
            "qty": 1,
            "reason": "end_of_backtest",
            "pnl": 0,
            "holding_days": 0,
            "holding_bars": 0,
            "return_pct": 0,
        },
    ]
    n = count_round_trips(pd.DataFrame(rows), datetime(2018, 1, 1))
    assert n == 2


def test_t_stat_formula(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("lab.screening.scorecard._trial_counts", lambda idea, runs_dir=None: (1, 1, 0))
    run_dir = tmp_path / "run"
    _write_lab_meta(run_dir)
    _write_gate_ok_files(run_dir, _growing_vs_flat(30), _many_trades(12))
    card = score_run(run_dir)
    assert card.years is not None and card.t_stat is not None
    assert card.t_stat == pytest.approx(card.strategy["sharpe"] * np.sqrt(card.years))


def test_scorecard_reports_adjustment_fields(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("lab.screening.scorecard._trial_counts", lambda idea, runs_dir=None: (1, 1, 0))
    run_dir = tmp_path / "run"
    _write_lab_meta(run_dir)
    equity = _growing_vs_flat(40)
    _write_gate_ok_files(run_dir, equity, _many_trades(12))

    # Add an early-ending symbol and an end_of_backtest close at unified_last.
    artifacts = run_dir / "artifacts"
    unified_last = equity.index[-1]
    early_last = equity.index[10]
    early = pd.DataFrame(
        {
            "open": [10.0, 11.0],
            "high": [12.0, 13.0],
            "low": [9.0, 10.0],
            "close": [10.5, 11.5],
            "volume": [1.0, 1.0],
        },
        index=pd.DatetimeIndex([equity.index[9], early_last], name="trade_date"),
    )
    early.to_csv(artifacts / "ohlcv_EARLY-USDT.csv")

    metrics = pd.read_csv(artifacts / "metrics.csv")
    metrics.loc[0, "dropped_target_adjustment_count"] = 0
    metrics.loc[0, "unfilled_plan_rejections"] = 7
    metrics.to_csv(artifacts / "metrics.csv", index=False)

    existing = (artifacts / "fills.jsonl").read_text(encoding="utf-8")
    early_fill = {
        "symbol": "EARLY-USDT",
        "timestamp": pd.Timestamp(unified_last).isoformat(),
        "bar_idx": len(equity) - 1,
        "action": "close",
        "signed_quantity": -1.0,
        "notional": 11.5,
        "execution_price": 11.5,
        "fee": 0.0,
        "margin": 11.5,
        "reason": "end_of_backtest",
        "holding_bars": None,
    }
    (artifacts / "fills.jsonl").write_text(
        existing + json.dumps(early_fill) + "\n",
        encoding="utf-8",
    )

    card = score_run(run_dir)
    assert card.verdict == "PASS"
    assert card.dropped_target_adjustments == 0
    assert card.unfilled_plan_rejections == 7
    assert card.ended_early_closes == 1
