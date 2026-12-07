"""Tests for lab.screening.run (no network; run_backtest is monkeypatched)."""

from __future__ import annotations

import hashlib
import json
from datetime import datetime, timedelta
from pathlib import Path

import pandas as pd
import pytest

from lab.screening.policy import SCREENING, ScreeningPolicy
from lab.screening.run import build_config, run_screening


def test_end_date_okx_stamp_close_within_cutoff() -> None:
    open_ts = datetime.fromisoformat(SCREENING.end_date).replace(hour=16, minute=0, second=0)
    close_ts = open_ts + timedelta(days=1)
    assert close_ts <= SCREENING.cutoff_utc


def test_build_config_uses_policy_end_date_and_fees() -> None:
    cfg = build_config(
        SCREENING,
        ["BTC-USDT"],
        start_date="2019-01-01",
        evaluation_start_date="2019-06-01",
    )
    assert cfg["end_date"] == SCREENING.end_date
    assert cfg["start_date"] == "2019-01-01"
    assert cfg["evaluation_start_date"] == "2019-06-01"
    assert cfg["maker_rate"] == SCREENING.fee_per_side
    assert cfg["taker_rate"] == SCREENING.fee_per_side
    assert cfg["commission"] == SCREENING.fee_per_side
    assert cfg["slippage"] == 0.0
    assert cfg["benchmark"] == SCREENING.benchmark
    assert cfg["source"] == "okx"
    assert cfg["interval"] == "1D"


def test_build_config_rejects_empty_codes_and_bad_eval_start() -> None:
    with pytest.raises(ValueError, match="codes"):
        build_config(SCREENING, [])
    with pytest.raises(ValueError, match="evaluation_start_date"):
        build_config(
            SCREENING,
            ["BTC-USDT"],
            start_date="2020-01-01",
            evaluation_start_date="2019-01-01",
        )


def test_build_config_passes_backtest_schema() -> None:
    from backtest.runner import BacktestConfigSchema

    cfg = build_config(SCREENING, ["BTC-USDT"])
    BacktestConfigSchema(**cfg)


def test_run_screening_rejects_missing_and_non_py(tmp_path: Path) -> None:
    missing = tmp_path / "nope.py"
    with pytest.raises(ValueError, match="does not exist"):
        run_screening(missing, ["BTC-USDT"])

    not_py = tmp_path / "strategy.txt"
    not_py.write_text("class SignalEngine: pass\n", encoding="utf-8")
    with pytest.raises(ValueError, match=r"\.py"):
        run_screening(not_py, ["BTC-USDT"])


def _write_passing_artifacts(run_dir: Path) -> None:
    """Minimal artifacts that satisfy the screening gate (used by monkeypatch)."""
    artifacts = run_dir / "artifacts"
    artifacts.mkdir(parents=True, exist_ok=True)
    (run_dir / "state.json").write_text(json.dumps({"status": "success"}), encoding="utf-8")

    idx = pd.DatetimeIndex(
        [
            datetime(2022, 12, 28, 16, 0, 0),
            datetime(2022, 12, 29, 16, 0, 0),
            datetime(2022, 12, 30, 16, 0, 0),
        ],
        name="trade_date",
    )
    ohlcv = pd.DataFrame(
        {
            "open": [100.0, 101.0, 102.0],
            "high": [101.0, 102.0, 103.0],
            "low": [99.0, 100.0, 101.0],
            "close": [100.5, 101.5, 102.5],
            "volume": [1.0, 1.0, 1.0],
        },
        index=idx,
    )
    ohlcv.to_csv(artifacts / "ohlcv_BTC-USDT.csv")
    pos = pd.DataFrame({"BTC-USDT": [1.0, 1.0, 1.0]}, index=idx)
    pos.index.name = "timestamp"
    pos.to_csv(artifacts / "positions.csv")
    pos.to_csv(artifacts / "target_positions.csv")
    pd.DataFrame(
        [
            {
                "crypto_maker_rate": SCREENING.fee_per_side,
                "crypto_taker_rate": SCREENING.fee_per_side,
                "benchmark_kind": "external",
                "benchmark_ticker": SCREENING.benchmark,
                "benchmark_label": SCREENING.benchmark,
            }
        ]
    ).to_csv(artifacts / "metrics.csv", index=False)
    fill = {
        "symbol": "BTC-USDT",
        "timestamp": "2022-12-30T16:00:00",
        "bar_idx": 2,
        "action": "open",
        "signed_quantity": 1.0,
        "notional": 102.0,
        "execution_price": 102.0,
        "fee": 0.0,
        "margin": 102.0,
        "reason": "signal",
        "holding_bars": None,
    }
    (artifacts / "fills.jsonl").write_text(json.dumps(fill) + "\n", encoding="utf-8")


def test_run_screening_writes_expected_files(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    strategy = tmp_path / "my_strategy.py"
    strategy_src = "class SignalEngine:\n    def generate(self, data_map):\n        return {}\n"
    strategy.write_text(strategy_src, encoding="utf-8")
    expected_sha = hashlib.sha256(strategy_src.encode("utf-8")).hexdigest()

    runs_root = tmp_path / "runs"
    monkeypatch.setattr("lab.screening.run.get_runs_dir", lambda: runs_root)

    def fake_run_backtest(run_dir: str, *, roots) -> str:  # noqa: ANN001
        _write_passing_artifacts(Path(run_dir))
        return json.dumps({"status": "ok"})

    monkeypatch.setattr("lab.screening.run.run_backtest", fake_run_backtest)
    monkeypatch.setattr(
        "lab.screening.run.FileRoots.from_config",
        classmethod(lambda cls, config: object()),
    )
    monkeypatch.setattr("lab.screening.run.get_env_config", lambda: type("C", (), {"api": object()})())

    run_dir, gate = run_screening(strategy, ["BTC-USDT"])
    assert gate.passed is True
    assert run_dir.parent == runs_root

    cfg = json.loads((run_dir / "config.json").read_text(encoding="utf-8"))
    assert cfg["end_date"] == SCREENING.end_date
    assert cfg["benchmark"] == "BTC-USDT"
    assert cfg["maker_rate"] == cfg["taker_rate"] == cfg["commission"] == SCREENING.fee_per_side

    copied = (run_dir / "code" / "signal_engine.py").read_text(encoding="utf-8")
    assert copied == strategy_src

    meta = json.loads((run_dir / "lab_meta.json").read_text(encoding="utf-8"))
    assert meta["strategy_sha256"] == expected_sha
    assert meta["codes"] == ["BTC-USDT"]
    assert meta["end_date"] == SCREENING.end_date
    assert "policy" in meta and meta["policy"]["cutoff_utc"].startswith("2023-01-01")

    gate_disk = json.loads((run_dir / "lab_gate.json").read_text(encoding="utf-8"))
    assert gate_disk["passed"] is True
    assert gate_disk["run_dir"] == str(run_dir)


def test_policy_screening_defaults() -> None:
    assert isinstance(SCREENING, ScreeningPolicy)
    assert SCREENING.source == "okx"
    assert SCREENING.interval == "1D"
    assert SCREENING.end_date == "2022-12-30"
    assert SCREENING.default_start_date == "2017-10-10"
    assert SCREENING.default_evaluation_start_date == "2018-01-01"
    assert SCREENING.initial_cash == 1_000_000
