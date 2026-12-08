"""Tests for research/test trial kind classification."""

from __future__ import annotations

import hashlib
import io
import json
from contextlib import redirect_stdout
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from lab.screening.policy import SCREENING, ScreeningPolicy, idea_kind, resolve_idea
from lab.screening.run import main as run_main
from lab.screening.run import run_screening
from lab.screening.scorecard import score_run
from lab.screening import scorecard as scorecard_mod
from lab.screening.screen import screen
from lab.screening.trial_guard import (
    TrialRefused,
    check_new_trial,
    collect_idea_fingerprints,
    resolve_kind_label,
)
from lab.screening.trials import count_trials_by_kind, list_trials, main as trials_main

_VALID_STRATEGY = """\
import pandas as pd


class SignalEngine:
    def generate(self, data_map):
        return {code: pd.Series(0.0, index=frame.index) for code, frame in data_map.items()}
"""


def _write_passing_artifacts(run_dir: Path) -> None:
    from lab.tests.test_run import _write_passing_artifacts as _wpa

    _wpa(run_dir)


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


def test_resolve_idea_values() -> None:
    assert resolve_idea(None) == "unlabeled"
    assert resolve_idea("") == "unlabeled"
    assert resolve_idea("   ") == "unlabeled"
    assert resolve_idea("ma-cross") == "ma-cross"
    assert resolve_idea("  heat-v1  ") == "heat-v1"
    with pytest.raises(ValueError):
        resolve_idea(123)
    with pytest.raises(ValueError):
        resolve_idea([])


def test_policy_kind_defaults() -> None:
    assert SCREENING.test_ideas == (
        "ma-cross",
        "unlabeled",
        "pipeline-rotation",
        "pipeline-rotation-ada",
    )
    assert SCREENING.legacy_ideas_without_kind == ("ma-cross", "unlabeled")
    assert ScreeningPolicy().test_ideas == (
        "ma-cross",
        "unlabeled",
        "pipeline-rotation",
        "pipeline-rotation-ada",
    )
    assert ScreeningPolicy().legacy_ideas_without_kind == ("ma-cross", "unlabeled")
    assert idea_kind("my-alpha", SCREENING) == "research"
    assert idea_kind("ma-cross", SCREENING) == "test"
    assert idea_kind("unlabeled", SCREENING) == "test"
    assert idea_kind("pipeline-rotation", SCREENING) == "test"
    assert idea_kind("pipeline-rotation-ada", SCREENING) == "test"


def _plant(
    runs_dir: Path,
    *,
    run_id: str,
    idea: str | None,
    strategy_sha: str = "a" * 64,
    codes: list[str] | None = None,
    created_at: str = "2020-01-01T00:00:00Z",
    kind: str | None = "research",
    omit_kind: bool = False,
) -> Path:
    path = runs_dir / run_id
    path.mkdir(parents=True, exist_ok=True)
    meta: dict[str, Any] = {
        "strategy_sha256": strategy_sha,
        "codes": list(codes or ["BTC-USDT"]),
        "created_at_utc": created_at,
    }
    if idea is not None:
        meta["idea"] = idea
    if not omit_kind:
        meta["kind"] = kind
    (path / "lab_meta.json").write_text(
        json.dumps(meta, indent=2) + "\n", encoding="utf-8"
    )
    return path


def test_new_run_writes_research_and_test_kind(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    strategy = tmp_path / "s.py"
    strategy.write_text(_VALID_STRATEGY, encoding="utf-8")
    runs_research = tmp_path / "runs_r"
    _patch_fake_backtest(monkeypatch, runs_research)
    run_dir, _, _ = run_screening(
        strategy, ["BTC-USDT"], idea="alpha-one", runs_dir=runs_research
    )
    meta = json.loads((run_dir / "lab_meta.json").read_text(encoding="utf-8"))
    assert meta["kind"] == "research"

    runs_test = tmp_path / "runs_t"
    _patch_fake_backtest(monkeypatch, runs_test)
    run_dir2, _, _ = run_screening(
        strategy, ["BTC-USDT"], idea="ma-cross", runs_dir=runs_test
    )
    meta2 = json.loads((run_dir2 / "lab_meta.json").read_text(encoding="utf-8"))
    assert meta2["kind"] == "test"


def test_missing_kind_non_legacy_refused_no_run_dir_no_llm(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runs_dir = tmp_path / "runs"
    bad = _plant(
        runs_dir,
        run_id="legacy-gap",
        idea="fresh-alpha",
        omit_kind=True,
    )

    strategy = tmp_path / "s.py"
    strategy.write_text(_VALID_STRATEGY, encoding="utf-8")
    _patch_fake_backtest(monkeypatch, runs_dir)
    create_called = False

    def should_not_create(*args, **kwargs):  # noqa: ANN002, ANN003
        nonlocal create_called
        create_called = True
        raise AssertionError("create_run_dir must not be called")

    monkeypatch.setattr(
        "lab.screening.run.RunStateStore.create_run_dir", should_not_create
    )
    before = {p.name for p in runs_dir.iterdir()}
    with pytest.raises(TrialRefused, match=str(bad)):
        run_screening(
            strategy, ["BTC-USDT"], idea="fresh-alpha", runs_dir=runs_dir
        )
    assert create_called is False
    assert {p.name for p in runs_dir.iterdir()} == before

    idea = "fresh-alpha"
    idea_dir = tmp_path / "lab" / "strategies" / idea
    idea_dir.mkdir(parents=True)
    idea_dir.joinpath("idea.md").write_text("x\n", encoding="utf-8")
    idea_dir.joinpath("codes.txt").write_text("BTC-USDT\n", encoding="utf-8")
    idea_dir.joinpath("signal_engine.py").write_text(_VALID_STRATEGY, encoding="utf-8")
    monkeypatch.setattr("lab.screening.screen._REPO_ROOT", tmp_path)
    llm_called = False

    def boom_factory():
        nonlocal llm_called
        llm_called = True
        raise AssertionError("LLM must not be called")

    with pytest.raises(TrialRefused, match=str(bad)):
        screen(
            idea,
            redraft=True,
            chat_factory=boom_factory,
            runs_dir=runs_dir,
        )
    assert llm_called is False


def test_missing_kind_legacy_counted_as_test(tmp_path: Path) -> None:
    runs_dir = tmp_path / "runs"
    path = _plant(
        runs_dir,
        run_id="old",
        idea="ma-cross",
        strategy_sha="b" * 64,
        omit_kind=True,
    )
    meta = json.loads((path / "lab_meta.json").read_text(encoding="utf-8"))
    assert "kind" not in meta
    assert resolve_kind_label(meta, run_dir=path, policy=SCREENING) == "test"
    rows = list_trials(runs_dir)
    assert rows[0]["kind"] == "test"
    research, test = count_trials_by_kind(runs_dir)
    assert research == 0
    assert test == 1
    fps = collect_idea_fingerprints("ma-cross", runs_dir, SCREENING)
    assert len(fps) == 1


def test_invalid_kind_refused(tmp_path: Path) -> None:
    runs_dir = tmp_path / "runs"
    bad = _plant(runs_dir, run_id="bad-kind", idea="alpha-x", kind="pipeline")
    with pytest.raises(TrialRefused, match=str(bad)):
        check_new_trial(
            "alpha-x",
            hashlib.sha256(_VALID_STRATEGY.encode()).hexdigest(),
            ["BTC-USDT"],
            runs_dir,
            SCREENING,
        )


def test_kind_consistency_mismatch_refused(tmp_path: Path) -> None:
    runs_dir = tmp_path / "runs"
    _plant(runs_dir, run_id="was-research", idea="flip-me", kind="research")
    policy_as_test = replace(SCREENING, test_ideas=("flip-me",))
    with pytest.raises(TrialRefused, match="kind mismatch"):
        collect_idea_fingerprints("flip-me", runs_dir, policy_as_test)

    runs_dir2 = tmp_path / "runs2"
    _plant(runs_dir2, run_id="was-test", idea="flip-me", kind="test")
    policy_as_research = replace(SCREENING, test_ideas=("ma-cross", "unlabeled"))
    assert idea_kind("flip-me", policy_as_research) == "research"
    with pytest.raises(TrialRefused, match="kind mismatch"):
        collect_idea_fingerprints("flip-me", runs_dir2, policy_as_research)


def test_missing_idea_field_resolves_unlabeled_as_test(tmp_path: Path) -> None:
    runs_dir = tmp_path / "runs"
    path = _plant(
        runs_dir,
        run_id="no-idea",
        idea=None,
        strategy_sha="c" * 64,
        created_at="2020-01-02T00:00:00Z",
        omit_kind=True,
    )
    meta = json.loads((path / "lab_meta.json").read_text(encoding="utf-8"))
    assert "idea" not in meta
    assert resolve_idea(meta.get("idea")) == "unlabeled"
    assert resolve_kind_label(meta, run_dir=path, policy=SCREENING) == "test"
    fps = collect_idea_fingerprints("unlabeled", runs_dir, SCREENING)
    assert len(fps) == 1
    research, test = count_trials_by_kind(runs_dir)
    assert research == 0
    assert test == 1


def test_scorecard_research_test_totals(tmp_path: Path) -> None:
    runs = tmp_path
    _plant(
        runs,
        run_id="r1",
        idea="alpha-a",
        kind="research",
        created_at="2020-01-01T00:00:00Z",
    )
    _plant(
        runs,
        run_id="r2",
        idea="alpha-b",
        kind="research",
        created_at="2020-01-02T00:00:00Z",
    )
    _plant(
        runs,
        run_id="t1",
        idea="ma-cross",
        kind="test",
        created_at="2020-01-03T00:00:00Z",
    )
    legacy = runs / "t2"
    legacy.mkdir()
    (legacy / "lab_meta.json").write_text(
        json.dumps(
            {
                "idea": "ma-cross",
                "strategy_sha256": "d" * 64,
                "codes": ["ETH-USDT"],
                "created_at_utc": "2020-01-04T00:00:00Z",
            }
        )
        + "\n",
        encoding="utf-8",
    )

    target = runs / "r1"
    (target / "state.json").write_text(
        json.dumps({"status": "failed"}), encoding="utf-8"
    )
    (target / "config.json").write_text("{}", encoding="utf-8")

    original = scorecard_mod._trial_counts

    def counts(idea, runs_dir=None):  # noqa: ANN001
        return original(idea, runs_dir=runs)

    scorecard_mod._trial_counts = counts  # type: ignore[assignment]
    try:
        card = score_run(target)
    finally:
        scorecard_mod._trial_counts = original  # type: ignore[assignment]

    assert card.trials_research_total == 2
    assert card.trials_test_total == 2
    assert card.trials_for_idea == 1


def test_trials_cli_shows_kind_and_split_totals(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _plant(
        tmp_path,
        run_id="a",
        idea="alpha-a",
        kind="research",
        created_at="2020-01-01T00:00:00Z",
    )
    _plant(
        tmp_path,
        run_id="b",
        idea="ma-cross",
        kind="test",
        created_at="2020-01-02T00:00:00Z",
    )
    monkeypatch.setattr("lab.screening.trials.get_runs_dir", lambda: tmp_path)
    buf = io.StringIO()
    with redirect_stdout(buf):
        assert trials_main([]) == 0
    out = buf.getvalue()
    assert "kind" in out.splitlines()[0]
    assert "research" in out
    assert "test" in out
    assert "research_trials=1" in out
    assert "test_trials=1" in out


def test_numeric_idea_refused_no_run_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runs_dir = tmp_path / "runs"
    bad = runs_dir / "num-idea"
    bad.mkdir(parents=True)
    (bad / "lab_meta.json").write_text(
        json.dumps(
            {
                "idea": 123,
                "kind": "research",
                "strategy_sha256": "f" * 64,
                "codes": ["BTC-USDT"],
                "created_at_utc": "2020-01-01T00:00:00Z",
            }
        )
        + "\n",
        encoding="utf-8",
    )
    strategy = tmp_path / "s.py"
    strategy.write_text(_VALID_STRATEGY, encoding="utf-8")
    _patch_fake_backtest(monkeypatch, runs_dir)
    create_called = False

    def should_not_create(*args, **kwargs):  # noqa: ANN002, ANN003
        nonlocal create_called
        create_called = True
        raise AssertionError("create_run_dir must not be called")

    monkeypatch.setattr(
        "lab.screening.run.RunStateStore.create_run_dir", should_not_create
    )
    before = {p.name for p in runs_dir.iterdir()}
    with pytest.raises(TrialRefused, match=str(bad)):
        run_screening(
            strategy, ["BTC-USDT"], idea="alpha-num", runs_dir=runs_dir
        )
    assert create_called is False
    assert {p.name for p in runs_dir.iterdir()} == before
    code = run_main(
        ["--idea", "alpha-num", "--strategy", str(strategy), "--codes", "BTC-USDT"]
    )
    assert code == 2
    assert {p.name for p in runs_dir.iterdir()} == before


def test_cli_missing_kind_non_legacy_exit_2(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runs_dir = tmp_path / "runs"
    bad = runs_dir / "gap"
    bad.mkdir(parents=True)
    (bad / "lab_meta.json").write_text(
        json.dumps(
            {
                "idea": "new-idea",
                "strategy_sha256": "e" * 64,
                "codes": ["BTC-USDT"],
                "created_at_utc": "2020-01-01T00:00:00Z",
            }
        )
        + "\n",
        encoding="utf-8",
    )
    strategy = tmp_path / "s.py"
    strategy.write_text(_VALID_STRATEGY, encoding="utf-8")
    _patch_fake_backtest(monkeypatch, runs_dir)
    before = {p.name for p in runs_dir.iterdir()}
    code = run_main(
        ["--idea", "new-idea", "--strategy", str(strategy), "--codes", "BTC-USDT"]
    )
    assert code == 2
    assert {p.name for p in runs_dir.iterdir()} == before
    assert bad.name in before
