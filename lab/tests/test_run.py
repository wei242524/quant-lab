"""Tests for lab.screening.run (no network; run_backtest is monkeypatched)."""

from __future__ import annotations

import hashlib
import inspect
import json
import sys
from datetime import datetime, timedelta
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from lab.screening.policy import SCREENING, ScreeningPolicy
from lab.screening.run import build_config, main, run_screening
from lab.screening.scorecard import compute_equity_stats
from lab.screening.trial_guard import TrialRefused, config_fingerprint

_KNOWN_STDOUT = "KNOWN_STDOUT_MARKER"
_KNOWN_STDERR = "KNOWN_STDERR_MARKER"


def test_end_date_binance_stamp_close_within_cutoff() -> None:
    open_ts = datetime.fromisoformat(SCREENING.end_date).replace(
        hour=0, minute=0, second=0
    )
    close_ts = open_ts + timedelta(days=1)
    assert close_ts <= SCREENING.cutoff_utc


def test_build_config_uses_policy_dates_and_fees() -> None:
    cfg = build_config(SCREENING, ["BTC-USDT"])
    assert cfg["end_date"] == SCREENING.end_date
    assert cfg["start_date"] == SCREENING.default_start_date
    assert cfg["evaluation_start_date"] == SCREENING.default_evaluation_start_date
    assert cfg["maker_rate"] == SCREENING.fee_per_side
    assert cfg["taker_rate"] == SCREENING.fee_per_side
    assert cfg["commission"] == SCREENING.fee_per_side
    assert cfg["slippage"] == 0.0
    assert cfg["benchmark"] == SCREENING.benchmark
    assert cfg["source"] == "binance"
    assert cfg["frozen_data_manifest"] == SCREENING.snapshot_manifest
    assert cfg["interval"] == "1D"
    assert cfg["position_adjustment"] == SCREENING.position_adjustment
    assert cfg["position_adjustment"] == "hold"


def test_build_config_rejects_empty_codes() -> None:
    with pytest.raises(ValueError, match="codes"):
        build_config(SCREENING, [])


def test_build_config_and_run_screening_reject_date_overrides() -> None:
    sig = inspect.signature(build_config)
    assert "start_date" not in sig.parameters
    assert "evaluation_start_date" not in sig.parameters
    with pytest.raises(TypeError):
        build_config(  # type: ignore[call-arg]
            SCREENING,
            ["BTC-USDT"],
            start_date="2019-01-01",
        )
    with pytest.raises(TypeError):
        build_config(  # type: ignore[call-arg]
            SCREENING,
            ["BTC-USDT"],
            evaluation_start_date="2019-06-01",
        )

    run_sig = inspect.signature(run_screening)
    assert "start_date" not in run_sig.parameters
    assert "evaluation_start_date" not in run_sig.parameters


def test_build_config_passes_backtest_schema() -> None:
    from backtest.runner import BacktestConfigSchema

    cfg = build_config(SCREENING, ["BTC-USDT"])
    BacktestConfigSchema(**cfg)


def test_run_screening_rejects_missing_and_non_py(tmp_path: Path) -> None:
    missing = tmp_path / "nope.py"
    with pytest.raises(ValueError, match="does not exist"):
        run_screening(missing, ["BTC-USDT"], idea="demo")

    not_py = tmp_path / "strategy.txt"
    not_py.write_text("class SignalEngine: pass\n", encoding="utf-8")
    with pytest.raises(ValueError, match=r"\.py"):
        run_screening(not_py, ["BTC-USDT"], idea="demo")


def _write_passing_artifacts(run_dir: Path) -> None:
    artifacts = run_dir / "artifacts"
    artifacts.mkdir(parents=True, exist_ok=True)
    (run_dir / "state.json").write_text(json.dumps({"status": "success"}), encoding="utf-8")

    n = 40
    idx = pd.date_range("2018-01-01 16:00:00", periods=n, freq="D")
    rng = np.random.default_rng(0)
    rets = 0.002 + 0.01 * rng.standard_normal(n)
    strat = 1_000_000 * np.cumprod(1.0 + rets)
    bench = np.full(n, 1_000_000.0)
    equity = pd.DataFrame({"equity": strat, "benchmark_equity": bench}, index=idx)
    equity["ret"] = equity["equity"].pct_change().fillna(0.0)
    equity["drawdown"] = 0.0
    equity["active_ret"] = 0.0
    equity.index.name = "timestamp"
    equity.to_csv(artifacts / "equity.csv")

    ohlcv = pd.DataFrame(
        {
            "open": strat,
            "high": strat + 1,
            "low": strat - 1,
            "close": strat,
            "volume": np.ones(n),
        },
        index=idx,
    )
    ohlcv.index.name = "trade_date"
    ohlcv.to_csv(artifacts / "ohlcv_BTC-USDT.csv")

    pos = pd.DataFrame({"BTC-USDT": np.ones(n)}, index=idx)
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
                "crypto_maker_rate": SCREENING.fee_per_side,
                "crypto_taker_rate": SCREENING.fee_per_side,
                "benchmark_kind": "external",
                "benchmark_ticker": SCREENING.benchmark,
                "benchmark_label": SCREENING.benchmark,
                "dropped_target_adjustment_count": 0,
                "unfilled_plan_rejections": 0,
            }
        ]
    ).to_csv(artifacts / "metrics.csv", index=False)

    trade_rows = []
    for i in range(12):
        entry = idx[i]
        exit_ = idx[i + 1]
        trade_rows.append(
            {
                "timestamp": pd.Timestamp(entry).isoformat(),
                "code": "BTC-USDT",
                "side": "buy",
                "price": float(strat[i]),
                "qty": 1.0,
                "reason": "signal",
                "pnl": 0.0,
                "holding_days": 0,
                "holding_bars": 0.0,
                "return_pct": 0.0,
                "event": "entry",
            }
        )
        trade_rows.append(
            {
                "timestamp": pd.Timestamp(exit_).isoformat(),
                "code": "BTC-USDT",
                "side": "sell",
                "price": float(strat[i + 1]),
                "qty": 1.0,
                "reason": "end_of_backtest" if i == 11 else "signal",
                "pnl": 1.0,
                "holding_days": 1,
                "holding_bars": 1.0,
                "return_pct": 1.0,
                "event": "exit",
            }
        )
    pd.DataFrame(trade_rows).to_csv(artifacts / "trades.csv", index=False)

    fill = {
        "symbol": "BTC-USDT",
        "timestamp": pd.Timestamp(idx[-1]).isoformat(),
        "bar_idx": n - 1,
        "action": "open",
        "signed_quantity": 1.0,
        "notional": float(strat[-1]),
        "execution_price": float(strat[-1]),
        "fee": 0.0,
        "margin": float(strat[-1]),
        "reason": "signal",
        "holding_bars": None,
    }
    (artifacts / "fills.jsonl").write_text(json.dumps(fill) + "\n", encoding="utf-8")


_VALID_STRATEGY = """\
import pandas as pd


class SignalEngine:
    def generate(self, data_map):
        return {code: pd.Series(0.0, index=frame.index) for code, frame in data_map.items()}
"""


def _plant_run(
    runs_dir: Path,
    *,
    idea: str,
    strategy_sha: str,
    codes: list[str],
    run_id: str,
    created_at: str,
    kind: str | None = "research",
) -> None:
    path = runs_dir / run_id
    path.mkdir(parents=True)
    meta: dict = {
        "idea": idea,
        "strategy_sha256": strategy_sha,
        "codes": list(codes),
        "created_at_utc": created_at,
    }
    if kind is not None:
        meta["kind"] = kind
    (path / "lab_meta.json").write_text(
        json.dumps(meta, indent=2) + "\n", encoding="utf-8"
    )


def _patch_fake_backtest(monkeypatch: pytest.MonkeyPatch, runs_root: Path) -> None:
    monkeypatch.setattr("lab.screening.run.get_runs_dir", lambda: runs_root)
    monkeypatch.setattr("lab.screening.trials.get_runs_dir", lambda: runs_root)

    def fake_run_backtest(run_dir: str, *, roots) -> str:  # noqa: ANN001
        _write_passing_artifacts(Path(run_dir))
        return json.dumps({"status": "ok"})

    monkeypatch.setattr("lab.screening.run.run_backtest", fake_run_backtest)
    monkeypatch.setattr(
        "lab.screening.run.FileRoots.from_config",
        classmethod(lambda cls, config: object()),
    )
    monkeypatch.setattr(
        "lab.screening.run.get_env_config",
        lambda: type("C", (), {"api": object()})(),
    )


def test_run_screening_writes_expected_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    strategy = tmp_path / "my_strategy.py"
    strategy_src = _VALID_STRATEGY
    strategy.write_text(strategy_src, encoding="utf-8")
    expected_sha = hashlib.sha256(strategy_src.encode("utf-8")).hexdigest()

    runs_root = tmp_path / "runs"
    _patch_fake_backtest(monkeypatch, runs_root)

    run_dir, card, config_index = run_screening(
        strategy, ["BTC-USDT"], idea="ma-cross"
    )
    assert card.verdict == "PASS"
    assert config_index == 1
    assert run_dir.parent == runs_root

    cfg = json.loads((run_dir / "config.json").read_text(encoding="utf-8"))
    assert cfg["end_date"] == SCREENING.end_date
    assert cfg["start_date"] == SCREENING.default_start_date
    assert cfg["evaluation_start_date"] == SCREENING.default_evaluation_start_date
    assert cfg["benchmark"] == "BTC-USDT"
    assert cfg["source"] == "binance"
    assert cfg["frozen_data_manifest"] == SCREENING.snapshot_manifest
    assert cfg["maker_rate"] == cfg["taker_rate"] == cfg["commission"] == SCREENING.fee_per_side

    copied = (run_dir / "code" / "signal_engine.py").read_text(encoding="utf-8")
    assert copied == strategy_src

    meta = json.loads((run_dir / "lab_meta.json").read_text(encoding="utf-8"))
    assert meta["strategy_sha256"] == expected_sha
    assert meta["idea"] == "ma-cross"
    assert meta["kind"] == "test"
    assert meta["codes"] == ["BTC-USDT"]
    assert meta["end_date"] == SCREENING.end_date
    assert meta["frozen_data_manifest"] == SCREENING.snapshot_manifest
    assert meta["snapshot_manifest_sha256"] == SCREENING.snapshot_manifest_sha256
    assert "policy" in meta and meta["policy"]["cutoff_utc"].startswith("2023-01-01")

    gate_disk = json.loads((run_dir / "lab_gate.json").read_text(encoding="utf-8"))
    assert gate_disk["passed"] is True
    score_disk = json.loads((run_dir / "lab_scorecard.json").read_text(encoding="utf-8"))
    assert score_disk["verdict"] == "PASS"
    assert score_disk["idea"] == "ma-cross"


def test_cli_invalid_idea_exit_2() -> None:
    assert main(["--idea", "Bad_Idea", "--strategy", "x.py", "--codes", "BTC-USDT"]) == 2


def test_cli_start_date_argparse_error_exit_2() -> None:
    code = main(
        [
            "--idea",
            "demo",
            "--strategy",
            "x.py",
            "--codes",
            "BTC-USDT",
            "--start-date",
            "2019-01-01",
        ]
    )
    assert code == 2


def test_cli_exception_after_run_dir_exit_1(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    strategy = tmp_path / "s.py"
    strategy.write_text(_VALID_STRATEGY, encoding="utf-8")
    runs_root = tmp_path / "runs"
    monkeypatch.setattr("lab.screening.run.get_runs_dir", lambda: runs_root)

    def boom(run_dir: str, *, roots):  # noqa: ANN001
        raise RuntimeError("engine exploded")

    monkeypatch.setattr("lab.screening.run.run_backtest", boom)
    monkeypatch.setattr(
        "lab.screening.run.FileRoots.from_config",
        classmethod(lambda cls, config: object()),
    )
    monkeypatch.setattr(
        "lab.screening.run.get_env_config",
        lambda: type("C", (), {"api": object()})(),
    )

    code = main(
        [
            "--idea",
            "demo",
            "--strategy",
            str(strategy),
            "--codes",
            "BTC-USDT",
        ]
    )
    assert code == 1
    created = list(runs_root.iterdir())
    assert len(created) == 1


def test_cli_codecheck_failure_exit_2_no_run_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    strategy = tmp_path / "bad.py"
    strategy.write_text(
        "import requests\nclass SignalEngine:\n    def generate(self, data_map):\n        return {}\n",
        encoding="utf-8",
    )
    runs_root = tmp_path / "runs"
    monkeypatch.setattr("lab.screening.run.get_runs_dir", lambda: runs_root)
    created_before = False

    def should_not_create(*args, **kwargs):  # noqa: ANN002, ANN003
        nonlocal created_before
        created_before = True
        raise AssertionError("create_run_dir must not be called after codecheck failure")

    monkeypatch.setattr(
        "lab.screening.run.RunStateStore.create_run_dir", should_not_create
    )

    code = main(
        [
            "--idea",
            "demo",
            "--strategy",
            str(strategy),
            "--codes",
            "BTC-USDT",
        ]
    )
    assert code == 2
    assert created_before is False
    assert not runs_root.exists() or list(runs_root.iterdir()) == []


def test_cli_config_cap_new_fingerprint_exit_2_no_run_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    idea = "cap-idea"
    strategy = tmp_path / "new.py"
    strategy.write_text(_VALID_STRATEGY, encoding="utf-8")
    runs_root = tmp_path / "runs"
    for i in range(3):
        _plant_run(
            runs_root,
            idea=idea,
            strategy_sha=f"{'a' * 63}{i}",
            codes=["BTC-USDT"],
            run_id=f"old{i}",
            created_at=f"2020-01-0{i + 1}T00:00:00Z",
        )
    before = {p.name for p in runs_root.iterdir()}
    _patch_fake_backtest(monkeypatch, runs_root)
    create_called = False

    def should_not_create(*args, **kwargs):  # noqa: ANN002, ANN003
        nonlocal create_called
        create_called = True
        raise AssertionError("create_run_dir must not be called when trial refused")

    monkeypatch.setattr(
        "lab.screening.run.RunStateStore.create_run_dir", should_not_create
    )

    code = main(
        [
            "--idea",
            idea,
            "--strategy",
            str(strategy),
            "--codes",
            "BTC-USDT",
        ]
    )
    assert code == 2
    assert create_called is False
    assert {p.name for p in runs_root.iterdir()} == before


def test_cli_corrupt_lab_meta_exit_2_no_run_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    strategy = tmp_path / "s.py"
    strategy.write_text(_VALID_STRATEGY, encoding="utf-8")
    runs_root = tmp_path / "runs"
    bad = runs_root / "corrupt_run"
    bad.mkdir(parents=True)
    (bad / "lab_meta.json").write_text("{not-json", encoding="utf-8")
    before = {p.name for p in runs_root.iterdir()}
    _patch_fake_backtest(monkeypatch, runs_root)
    create_called = False

    def should_not_create(*args, **kwargs):  # noqa: ANN002, ANN003
        nonlocal create_called
        create_called = True
        raise AssertionError("create_run_dir must not be called when meta is corrupt")

    monkeypatch.setattr(
        "lab.screening.run.RunStateStore.create_run_dir", should_not_create
    )

    code = main(
        [
            "--idea",
            "demo",
            "--strategy",
            str(strategy),
            "--codes",
            "BTC-USDT",
        ]
    )
    assert code == 2
    assert create_called is False
    assert {p.name for p in runs_root.iterdir()} == before


def test_cli_existing_fingerprint_proceeds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    idea = "same-fp"
    strategy = tmp_path / "s.py"
    strategy_src = _VALID_STRATEGY
    strategy.write_text(strategy_src, encoding="utf-8")
    strategy_sha = hashlib.sha256(strategy_src.encode("utf-8")).hexdigest()
    codes = ["BTC-USDT"]
    runs_root = tmp_path / "runs"
    for i in range(3):
        sha = strategy_sha if i == 0 else f"{'b' * 63}{i}"
        _plant_run(
            runs_root,
            idea=idea,
            strategy_sha=sha,
            codes=codes,
            run_id=f"exist{i}",
            created_at=f"2020-03-0{i + 1}T00:00:00Z",
        )
    assert config_fingerprint(strategy_sha, codes) == config_fingerprint(
        strategy_sha, codes
    )
    before = {p.name for p in runs_root.iterdir()}
    _patch_fake_backtest(monkeypatch, runs_root)

    code = main(
        [
            "--idea",
            idea,
            "--strategy",
            str(strategy),
            "--codes",
            "BTC-USDT",
        ]
    )
    assert code == 0
    after = {p.name for p in runs_root.iterdir()}
    assert len(after - before) == 1


def test_run_screening_refuses_before_create_run_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    strategy = tmp_path / "s.py"
    strategy.write_text(_VALID_STRATEGY, encoding="utf-8")
    runs_root = tmp_path / "runs"
    for i in range(3):
        _plant_run(
            runs_root,
            idea="refuse-me",
            strategy_sha=f"{'c' * 63}{i}",
            codes=["ETH-USDT"],
            run_id=f"r{i}",
            created_at=f"2020-04-0{i + 1}T00:00:00Z",
        )
    _patch_fake_backtest(monkeypatch, runs_root)
    create_called = False

    def should_not_create(*args, **kwargs):  # noqa: ANN002, ANN003
        nonlocal create_called
        create_called = True
        raise AssertionError("must not create run dir")

    monkeypatch.setattr(
        "lab.screening.run.RunStateStore.create_run_dir", should_not_create
    )

    with pytest.raises(TrialRefused, match="config cap"):
        run_screening(
            strategy,
            ["ETH-USDT"],
            idea="refuse-me",
            runs_dir=runs_root,
        )
    assert create_called is False


def test_policy_screening_defaults() -> None:
    assert isinstance(SCREENING, ScreeningPolicy)
    assert SCREENING.source == "binance"
    assert SCREENING.interval == "1D"
    assert SCREENING.end_date == "2022-12-30"
    assert SCREENING.default_start_date == "2017-10-10"
    assert SCREENING.default_evaluation_start_date == "2018-01-01"
    assert SCREENING.initial_cash == 1_000_000
    assert SCREENING.min_round_trips == 10
    assert SCREENING.max_configs_per_idea == 3
    assert SCREENING.position_adjustment == "hold"
    assert SCREENING.snapshot_manifest.endswith(
        "binance_1d_2017-10-10_2022-12-30/manifest.json"
    )
    assert len(SCREENING.snapshot_manifest_sha256) == 64
    assert SCREENING.test_ideas == (
        "ma-cross",
        "unlabeled",
        "pipeline-rotation",
        "pipeline-rotation-ada",
    )


def test_policy_source_binance_is_crypto_engine_and_365_bars() -> None:
    from backtest.engines.crypto import CryptoEngine
    from backtest.metrics import calc_bars_per_year
    from backtest.runner import _select_market_engine

    label = SCREENING.source
    assert label == "binance"
    engine = _select_market_engine(label, {"source": label}, ["BTC-USDT"])
    assert isinstance(engine, CryptoEngine)
    assert calc_bars_per_year(SCREENING.interval, label) == 365


def test_run_screening_refuses_before_run_dir_on_manifest_mismatch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from dataclasses import replace

    strategy = tmp_path / "s.py"
    strategy.write_text(_VALID_STRATEGY, encoding="utf-8")
    runs_root = tmp_path / "runs"
    _patch_fake_backtest(monkeypatch, runs_root)

    decoy = tmp_path / "manifest.json"
    decoy.write_text("{}", encoding="utf-8")
    policy = replace(
        SCREENING,
        snapshot_manifest=str(decoy),
        snapshot_manifest_sha256="0" * 64,
    )

    create_called = False

    def should_not_create(*args, **kwargs):  # noqa: ANN002, ANN003
        nonlocal create_called
        create_called = True
        raise AssertionError("must not create run dir")

    monkeypatch.setattr(
        "lab.screening.run.RunStateStore.create_run_dir", should_not_create
    )

    with pytest.raises(ValueError, match="sha256 mismatch"):
        run_screening(
            strategy,
            ["BTC-USDT"],
            idea="ma-cross",
            policy=policy,
            runs_dir=runs_root,
        )
    assert create_called is False
    assert not runs_root.exists() or not any(runs_root.iterdir())


def test_frozen_screening_config_never_calls_network_loaders(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Frozen config must not touch live loaders; poison network paths."""
    from src.config.accessor import get_env_config
    from src.tools.path_utils import FileRoots
    from backtest.runner import fetch_data_map

    cfg = build_config(SCREENING, ["BTC-USDT"])
    assert cfg["frozen_data_manifest"] == SCREENING.snapshot_manifest

    def boom(*_a, **_k):  # noqa: ANN002, ANN003
        raise AssertionError("network loader must not be called")

    # Live path entry points — frozen_data_manifest must never reach these.
    monkeypatch.setattr("backtest.runner._fetch_source_data_map", boom)
    monkeypatch.setattr("backtest.runner._get_loader", boom)
    import urllib.request

    monkeypatch.setattr(urllib.request, "urlopen", boom)

    roots = FileRoots.from_config(get_env_config().api)
    # Only BTC from the sealed snapshot — not a full backtest.
    slim = {
        **cfg,
        "codes": ["BTC-USDT"],
        "start_date": "2022-12-01",
        "end_date": "2022-12-30",
    }
    result = fetch_data_map(slim, roots=roots)
    assert "BTC-USDT" in result.data_map
    assert not result.data_map["BTC-USDT"].empty


def _patch_printing_backtest(
    monkeypatch: pytest.MonkeyPatch,
    runs_root: Path,
    *,
    raise_after: bool = False,
) -> None:
    monkeypatch.setattr("lab.screening.run.get_runs_dir", lambda: runs_root)
    monkeypatch.setattr("lab.screening.trials.get_runs_dir", lambda: runs_root)

    def fake_run_backtest(run_dir: str, *, roots) -> str:  # noqa: ANN001
        print(_KNOWN_STDOUT)
        print(_KNOWN_STDERR, file=sys.stderr)
        if raise_after:
            raise RuntimeError("engine exploded after print")
        _write_passing_artifacts(Path(run_dir))
        return json.dumps({"status": "ok"})

    monkeypatch.setattr("lab.screening.run.run_backtest", fake_run_backtest)
    monkeypatch.setattr(
        "lab.screening.run.FileRoots.from_config",
        classmethod(lambda cls, config: object()),
    )
    monkeypatch.setattr(
        "lab.screening.run.get_env_config",
        lambda: type("C", (), {"api": object()})(),
    )


def test_runner_output_captured_not_echoed_by_default(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    strategy = tmp_path / "s.py"
    strategy.write_text(_VALID_STRATEGY, encoding="utf-8")
    runs_root = tmp_path / "runs"
    _patch_printing_backtest(monkeypatch, runs_root)

    run_dir, _, _ = run_screening(strategy, ["BTC-USDT"], idea="demo")
    captured = capsys.readouterr()
    assert _KNOWN_STDOUT not in captured.out
    assert _KNOWN_STDOUT not in captured.err
    assert _KNOWN_STDERR not in captured.out
    assert _KNOWN_STDERR not in captured.err
    log_text = (run_dir / "runner_output.log").read_text(encoding="utf-8")
    assert _KNOWN_STDOUT in log_text
    assert _KNOWN_STDERR in log_text


def test_runner_output_echoed_when_verbose(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    strategy = tmp_path / "s.py"
    strategy.write_text(_VALID_STRATEGY, encoding="utf-8")
    runs_root = tmp_path / "runs"
    _patch_printing_backtest(monkeypatch, runs_root)

    run_dir, _, _ = run_screening(
        strategy, ["BTC-USDT"], idea="demo", echo=True
    )
    captured = capsys.readouterr()
    assert _KNOWN_STDOUT in captured.out
    assert _KNOWN_STDERR in captured.err
    log_text = (run_dir / "runner_output.log").read_text(encoding="utf-8")
    assert _KNOWN_STDOUT in log_text
    assert _KNOWN_STDERR in log_text

    capsys.readouterr()  # clear
    code = main(
        [
            "--idea",
            "demo2",
            "--strategy",
            str(strategy),
            "--codes",
            "BTC-USDT",
            "--verbose",
        ]
    )
    assert code == 0
    captured = capsys.readouterr()
    assert _KNOWN_STDOUT in captured.out
    assert _KNOWN_STDERR in captured.err


def test_runner_output_log_written_when_backtest_raises(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    strategy = tmp_path / "s.py"
    strategy.write_text(_VALID_STRATEGY, encoding="utf-8")
    runs_root = tmp_path / "runs"
    _patch_printing_backtest(monkeypatch, runs_root, raise_after=True)

    code = main(
        [
            "--idea",
            "demo",
            "--strategy",
            str(strategy),
            "--codes",
            "BTC-USDT",
        ]
    )
    assert code == 1
    captured = capsys.readouterr()
    assert _KNOWN_STDOUT not in captured.out
    assert _KNOWN_STDERR not in captured.err
    created = list(runs_root.iterdir())
    assert len(created) == 1
    log_path = created[0] / "runner_output.log"
    assert log_path.is_file()
    log_text = log_path.read_text(encoding="utf-8")
    assert _KNOWN_STDOUT in log_text
    assert _KNOWN_STDERR in log_text
