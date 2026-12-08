"""Tests for strategy preflight (codecheck + engine checks + smoke; no backtest)."""

from __future__ import annotations

from pathlib import Path

import pytest

from lab.screening.codecheck import check_strategy_source
from lab.screening.preflight import preflight_strategy
from lab.screening.run import main

_FLAT = '''\
import pandas as pd


class SignalEngine:
    def generate(self, data_map):
        return {
            code: pd.Series(0.0, index=frame.index)
            for code, frame in data_map.items()
        }
'''

_LITERAL_TOP_LEVEL = '''\
import pandas as pd

X = 28


class SignalEngine:
    def generate(self, data_map):
        _ = X
        return {
            code: pd.Series(0.0, index=frame.index)
            for code, frame in data_map.items()
        }
'''

_NONLITERAL_TOP_LEVEL = '''\
import pandas as pd

LOOKBACK = 28
MIN_CLOSES = LOOKBACK + 1


class SignalEngine:
    def generate(self, data_map):
        _ = MIN_CLOSES
        return {
            code: pd.Series(0.0, index=frame.index)
            for code, frame in data_map.items()
        }
'''

_REQUIRED_INIT_ARG = '''\
import pandas as pd


class SignalEngine:
    def __init__(self, lookback: int) -> None:
        self.lookback = lookback

    def generate(self, data_map):
        return {
            code: pd.Series(0.0, index=frame.index)
            for code, frame in data_map.items()
        }
'''

_RAGGED_ONLY_FAIL = '''\
import pandas as pd


class SignalEngine:
    def generate(self, data_map):
        # Aligned calendars share one index; ragged symbols do not.
        first = next(iter(data_map.values()))
        shared = first.index
        return {code: pd.Series(0.0, index=shared) for code in data_map}
'''


def test_nonliteral_top_level_run_exit_2_no_run_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    strategy = tmp_path / "bad_assign.py"
    strategy.write_text(_NONLITERAL_TOP_LEVEL, encoding="utf-8")
    runs_root = tmp_path / "runs"
    monkeypatch.setattr("lab.screening.run.get_runs_dir", lambda: runs_root)
    created = False

    def should_not_create(*args, **kwargs):  # noqa: ANN002, ANN003
        nonlocal created
        created = True
        raise AssertionError("create_run_dir must not run after preflight failure")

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
    assert created is False
    assert not runs_root.exists() or list(runs_root.iterdir()) == []


def test_literal_top_level_passes_preflight() -> None:
    preflight_strategy(_LITERAL_TOP_LEVEL)


def test_required_init_arg_run_exit_2_no_run_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    strategy = tmp_path / "bad_init.py"
    strategy.write_text(_REQUIRED_INIT_ARG, encoding="utf-8")
    runs_root = tmp_path / "runs"
    monkeypatch.setattr("lab.screening.run.get_runs_dir", lambda: runs_root)
    created = False

    def should_not_create(*args, **kwargs):  # noqa: ANN002, ANN003
        nonlocal created
        created = True
        raise AssertionError("create_run_dir must not run after preflight failure")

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
    assert created is False
    assert not runs_root.exists() or list(runs_root.iterdir()) == []


def test_ragged_only_failure_rejected() -> None:
    with pytest.raises(ValueError, match="Series index must equal the frame index"):
        preflight_strategy(_RAGGED_ONLY_FAIL)


def test_engine_check_non_value_error_becomes_violation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def boom(*_args, **_kwargs):  # noqa: ANN002, ANN003
        raise RuntimeError("synthetic engine failure")

    monkeypatch.setattr("backtest.runner._validate_signal_engine_source", boom)
    violations = check_strategy_source(_FLAT)
    assert violations
    assert any("RuntimeError" in v and "synthetic engine failure" in v for v in violations)
    # Must not raise out of check_strategy_source.
    assert all(isinstance(v, str) for v in violations)


def test_pipeline_strategies_pass_preflight() -> None:
    root = Path(__file__).resolve().parents[1] / "strategies"
    for name in ("pipeline-rotation", "pipeline-rotation-ada"):
        source = (root / name / "signal_engine.py").read_text(encoding="utf-8")
        preflight_strategy(source)
