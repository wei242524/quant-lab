"""Tests for lab.screening.screen (no network, no real LLM/backtest)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from lab.screening import draft as draft_mod
from lab.screening import screen as screen_mod
from lab.screening.policy import SCREENING, ScreeningPolicy
from lab.screening.scorecard import Scorecard
from lab.screening.screen import (
    config_fingerprint,
    load_codes,
    main,
    screen,
)

_GOOD_STRATEGY = '''\
import numpy as np
import pandas as pd


class SignalEngine:
    def generate(self, data_map):
        out = {}
        for code, frame in data_map.items():
            close = frame["close"]
            fast = close.rolling(20).mean()
            slow = close.rolling(50).mean()
            signal = (fast > slow).astype(float)
            signal = signal.where(slow.notna(), 0.0)
            out[code] = signal.fillna(0.0)
        return out
'''


class _FakeResponse:
    def __init__(self, content: str) -> None:
        self.content = content
        self.usage_metadata = {"input_tokens": 1, "output_tokens": 1, "total_tokens": 2}


class _FakeLLM:
    def __init__(self, replies: list[str], calls: list[int]) -> None:
        self.model_name = "fake-model"
        self._replies = list(replies)
        self._calls = calls

    def chat(self, messages, tools=None):  # noqa: ANN001
        assert tools is None
        self._calls.append(1)
        if not self._replies:
            raise AssertionError("unexpected LLM call")
        return _FakeResponse(self._replies.pop(0))


def _wrap(code: str) -> str:
    return f"```python\n{code.rstrip()}\n```"


def _sha(text: str) -> str:
    import hashlib

    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _prepare_idea(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    idea: str,
    *,
    idea_text: str = "hold when fast > slow\n",
    codes: list[str] | None = None,
    strategy: str | None = None,
    draft_log_success_sha: str | None = None,
) -> Path:
    idea_dir = tmp_path / "lab" / "strategies" / idea
    idea_dir.mkdir(parents=True)
    idea_dir.joinpath("idea.md").write_text(idea_text, encoding="utf-8")
    code_lines = codes if codes is not None else ["BTC-USDT"]
    idea_dir.joinpath("codes.txt").write_text(
        "\n".join(code_lines) + "\n", encoding="utf-8"
    )
    if strategy is not None:
        idea_dir.joinpath("signal_engine.py").write_text(strategy, encoding="utf-8")
    if draft_log_success_sha is not None:
        entry = {
            "outcome": "success",
            "idea_md_sha256": draft_log_success_sha,
            "attempt": 1,
        }
        idea_dir.joinpath("draft_log.jsonl").write_text(
            json.dumps(entry) + "\n", encoding="utf-8"
        )
    monkeypatch.setattr(screen_mod, "_REPO_ROOT", tmp_path)
    monkeypatch.setattr(draft_mod, "_REPO_ROOT", tmp_path)
    monkeypatch.setattr(draft_mod, "_SYSTEM_PROMPT_PATH", tmp_path / "sys.md")
    (tmp_path / "sys.md").write_text("system\n", encoding="utf-8")
    return idea_dir


def _plant_run(
    runs_dir: Path,
    *,
    idea: str,
    strategy_sha: str,
    codes: list[str],
    run_id: str,
    created_at: str,
) -> None:
    path = runs_dir / run_id
    path.mkdir(parents=True)
    meta = {
        "idea": idea,
        "strategy_sha256": strategy_sha,
        "codes": list(codes),
        "created_at_utc": created_at,
    }
    (path / "lab_meta.json").write_text(
        json.dumps(meta, indent=2) + "\n", encoding="utf-8"
    )


def _fake_card(run_dir: Path, idea: str, verdict: str = "PASS") -> Scorecard:
    return Scorecard(
        run_dir=str(run_dir),
        idea=idea,
        verdict=verdict,
        reasons=[],
        strategy={"total_return": 1.0, "sharpe": 0.6, "max_drawdown": -0.2},
        benchmark={"total_return": 0.2, "sharpe": 0.4, "max_drawdown": -0.3},
        round_trips=20,
        years=5.0,
        t_stat=1.2,
        trials_for_idea=1,
        trials_total=1,
        repo_dirty=False,
        gate={"passed": True, "violations": []},
    )


def test_load_codes_sorted_unique(tmp_path: Path) -> None:
    path = tmp_path / "codes.txt"
    path.write_text("# comment\n\nETH-USDT\nBTC-USDT\n", encoding="utf-8")
    assert load_codes(path) == ["BTC-USDT", "ETH-USDT"]


def test_load_codes_rejects_missing_empty_duplicate(tmp_path: Path) -> None:
    missing = tmp_path / "codes.txt"
    with pytest.raises(ValueError, match="not found"):
        load_codes(missing)
    empty = tmp_path / "empty.txt"
    empty.write_text("# only comments\n\n", encoding="utf-8")
    with pytest.raises(ValueError, match="empty"):
        load_codes(empty)
    dup = tmp_path / "dup.txt"
    dup.write_text("BTC-USDT\nBTC-USDT\n", encoding="utf-8")
    with pytest.raises(ValueError, match="duplicate"):
        load_codes(dup)


def test_no_signal_engine_drafts_then_runs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    idea = "screen-a"
    _prepare_idea(tmp_path, monkeypatch, idea, strategy=None)
    runs_dir = tmp_path / "runs"
    runs_dir.mkdir()
    calls: list[int] = []
    run_calls: list[Any] = []

    def fake_run(strategy_path, codes, **kwargs):  # noqa: ANN001, ANN003
        run_calls.append((Path(strategy_path), list(codes), kwargs))
        run_dir = runs_dir / "r1"
        run_dir.mkdir()
        return run_dir, _fake_card(run_dir, idea)

    run_dir, card, idx = screen(
        idea,
        chat_factory=lambda: _FakeLLM([_wrap(_GOOD_STRATEGY)], calls),
        run_fn=fake_run,
        runs_dir=runs_dir,
    )
    assert calls == [1]
    assert len(run_calls) == 1
    assert run_calls[0][0].name == "signal_engine.py"
    assert run_calls[0][1] == ["BTC-USDT"]
    assert run_calls[0][2]["start_date"] is None
    assert run_calls[0][2]["evaluation_start_date"] is None
    assert card.verdict == "PASS"
    assert idx == 1
    assert run_dir.name == "r1"


def test_idea_unchanged_skips_llm(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    idea = "screen-b"
    idea_text = "stable idea\n"
    _prepare_idea(
        tmp_path,
        monkeypatch,
        idea,
        idea_text=idea_text,
        strategy=_GOOD_STRATEGY,
        draft_log_success_sha=_sha(idea_text),
    )
    runs_dir = tmp_path / "runs"
    runs_dir.mkdir()
    run_calls: list[Any] = []

    def fake_run(strategy_path, codes, **kwargs):  # noqa: ANN001, ANN003
        run_calls.append(1)
        run_dir = runs_dir / "r1"
        run_dir.mkdir()
        return run_dir, _fake_card(run_dir, idea)

    def boom_factory():
        raise AssertionError("LLM must not be called")

    screen(idea, chat_factory=boom_factory, run_fn=fake_run, runs_dir=runs_dir)
    assert run_calls == [1]


def test_idea_changed_redrafts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    idea = "screen-c"
    _prepare_idea(
        tmp_path,
        monkeypatch,
        idea,
        idea_text="new idea text\n",
        strategy=_GOOD_STRATEGY,
        draft_log_success_sha=_sha("old idea text\n"),
    )
    runs_dir = tmp_path / "runs"
    runs_dir.mkdir()
    calls: list[int] = []

    def fake_run(strategy_path, codes, **kwargs):  # noqa: ANN001, ANN003
        run_dir = runs_dir / "r1"
        run_dir.mkdir()
        return run_dir, _fake_card(run_dir, idea)

    screen(
        idea,
        chat_factory=lambda: _FakeLLM([_wrap(_GOOD_STRATEGY)], calls),
        run_fn=fake_run,
        runs_dir=runs_dir,
    )
    assert calls == [1]


def test_redraft_flag_forces_draft(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    idea = "screen-d"
    idea_text = "unchanged\n"
    _prepare_idea(
        tmp_path,
        monkeypatch,
        idea,
        idea_text=idea_text,
        strategy=_GOOD_STRATEGY,
        draft_log_success_sha=_sha(idea_text),
    )
    runs_dir = tmp_path / "runs"
    runs_dir.mkdir()
    calls: list[int] = []

    def fake_run(strategy_path, codes, **kwargs):  # noqa: ANN001, ANN003
        run_dir = runs_dir / "r1"
        run_dir.mkdir()
        return run_dir, _fake_card(run_dir, idea)

    screen(
        idea,
        redraft=True,
        chat_factory=lambda: _FakeLLM([_wrap(_GOOD_STRATEGY)], calls),
        run_fn=fake_run,
        runs_dir=runs_dir,
    )
    assert calls == [1]


def test_cap_blocks_new_config_without_llm(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    idea = "screen-e"
    idea_text = "need new draft\n"
    _prepare_idea(
        tmp_path,
        monkeypatch,
        idea,
        idea_text=idea_text,
        strategy=None,
        draft_log_success_sha=_sha("old\n"),
    )
    runs_dir = tmp_path / "runs"
    for i in range(3):
        _plant_run(
            runs_dir,
            idea=idea,
            strategy_sha=f"{'a' * 63}{i}",
            codes=["BTC-USDT"],
            run_id=f"old{i}",
            created_at=f"2020-01-0{i + 1}T00:00:00Z",
        )
    run_called = False

    def fake_run(*args, **kwargs):  # noqa: ANN002, ANN003
        nonlocal run_called
        run_called = True
        raise AssertionError("run_fn must not be called")

    def boom_factory():
        raise AssertionError("LLM must not be called")

    with pytest.raises(ValueError, match="config cap"):
        screen(
            idea,
            chat_factory=boom_factory,
            run_fn=fake_run,
            runs_dir=runs_dir,
        )
    assert run_called is False
    monkeypatch.setattr(screen_mod, "get_runs_dir", lambda: runs_dir)
    assert main(["--idea", idea]) == 2


def test_cap_allows_rerun_same_fingerprint(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    idea = "screen-f"
    idea_text = "stable\n"
    strategy = _GOOD_STRATEGY
    strategy_sha = _sha(strategy)
    codes = ["BTC-USDT"]
    _prepare_idea(
        tmp_path,
        monkeypatch,
        idea,
        idea_text=idea_text,
        codes=codes,
        strategy=strategy,
        draft_log_success_sha=_sha(idea_text),
    )
    runs_dir = tmp_path / "runs"
    fp = config_fingerprint(strategy_sha, codes)
    # Three planted runs that collapse to three distinct fingerprints; one matches ours.
    _plant_run(
        runs_dir,
        idea=idea,
        strategy_sha=strategy_sha,
        codes=codes,
        run_id="same0",
        created_at="2020-01-01T00:00:00Z",
    )
    _plant_run(
        runs_dir,
        idea=idea,
        strategy_sha="b" * 64,
        codes=codes,
        run_id="other1",
        created_at="2020-01-02T00:00:00Z",
    )
    _plant_run(
        runs_dir,
        idea=idea,
        strategy_sha="c" * 64,
        codes=codes,
        run_id="other2",
        created_at="2020-01-03T00:00:00Z",
    )
    assert fp == config_fingerprint(strategy_sha, codes)

    def boom_factory():
        raise AssertionError("LLM must not be called")

    def fake_run(strategy_path, codes_arg, **kwargs):  # noqa: ANN001, ANN003
        run_dir = runs_dir / "rerun"
        run_dir.mkdir()
        return run_dir, _fake_card(run_dir, idea)

    _, _, idx = screen(
        idea,
        chat_factory=boom_factory,
        run_fn=fake_run,
        runs_dir=runs_dir,
    )
    assert idx == 1


def test_different_codes_count_as_new_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    idea = "screen-g"
    idea_text = "stable\n"
    strategy = _GOOD_STRATEGY
    strategy_sha = _sha(strategy)
    _prepare_idea(
        tmp_path,
        monkeypatch,
        idea,
        idea_text=idea_text,
        codes=["ETH-USDT"],
        strategy=strategy,
        draft_log_success_sha=_sha(idea_text),
    )
    runs_dir = tmp_path / "runs"
    for i in range(3):
        _plant_run(
            runs_dir,
            idea=idea,
            strategy_sha=strategy_sha,
            codes=["BTC-USDT"],
            run_id=f"btc{i}",
            created_at=f"2020-01-0{i + 1}T00:00:00Z",
        )
    # Three runs share one fingerprint (same strategy+BTC). Cap counts unique fps.
    # Only 1 unique fingerprint exists; ETH codes make a second — should run.
    # Re-read test 7: "Same strategy, different codes.txt -> counted as a new config."
    # So fingerprint differs. With only 1 unique existing, we're under cap.
    # Strengthen: plant 3 unique fps, then ETH is 4th and should refuse without draft.
    runs_dir2 = tmp_path / "runs2"
    _prepare_idea(
        tmp_path,
        monkeypatch,
        "screen-g2",
        idea_text=idea_text,
        codes=["ETH-USDT"],
        strategy=strategy,
        draft_log_success_sha=_sha(idea_text),
    )
    for i in range(3):
        _plant_run(
            runs_dir2,
            idea="screen-g2",
            strategy_sha=f"{'d' * 63}{i}",
            codes=["BTC-USDT"],
            run_id=f"u{i}",
            created_at=f"2020-02-0{i + 1}T00:00:00Z",
        )

    def boom_factory():
        raise AssertionError("LLM must not be called")

    with pytest.raises(ValueError, match="config cap"):
        screen(
            "screen-g2",
            chat_factory=boom_factory,
            run_fn=lambda *a, **k: (_ for _ in ()).throw(AssertionError()),
            runs_dir=runs_dir2,
        )

    # Positive: different codes produce a different fingerprint string.
    fp_btc = config_fingerprint(strategy_sha, ["BTC-USDT"])
    fp_eth = config_fingerprint(strategy_sha, ["ETH-USDT"])
    assert fp_btc != fp_eth


def test_draft_failure_exit_2_no_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    idea = "screen-h"
    _prepare_idea(tmp_path, monkeypatch, idea, strategy=None)
    runs_dir = tmp_path / "runs"
    runs_dir.mkdir()
    run_called = False

    def fake_run(*args, **kwargs):  # noqa: ANN002, ANN003
        nonlocal run_called
        run_called = True
        raise AssertionError("run_fn must not be called")

    monkeypatch.setattr(
        screen_mod,
        "draft_strategy",
        lambda *a, **k: (_ for _ in ()).throw(RuntimeError("draft blew up")),
    )
    code = main(["--idea", idea])
    assert code == 2
    assert run_called is False


def test_cli_codes_errors_exit_2(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    idea = "screen-i"
    idea_dir = tmp_path / "lab" / "strategies" / idea
    idea_dir.mkdir(parents=True)
    idea_dir.joinpath("idea.md").write_text("x\n", encoding="utf-8")
    monkeypatch.setattr(screen_mod, "_REPO_ROOT", tmp_path)
    assert main(["--idea", idea]) == 2  # missing codes.txt

    idea_dir.joinpath("codes.txt").write_text("\n# none\n", encoding="utf-8")
    assert main(["--idea", idea]) == 2

    idea_dir.joinpath("codes.txt").write_text("AAA\nAAA\n", encoding="utf-8")
    assert main(["--idea", idea]) == 2


def test_policy_max_configs_default() -> None:
    assert SCREENING.max_configs_per_idea == 3
    assert ScreeningPolicy().max_configs_per_idea == 3


def _assert_fail_closed_before_llm_and_run(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    idea: str,
    runs_dir: Path,
    *,
    path_fragment: str,
) -> None:
    idea_text = "stable\n"
    _prepare_idea(
        tmp_path,
        monkeypatch,
        idea,
        idea_text=idea_text,
        strategy=_GOOD_STRATEGY,
        draft_log_success_sha=_sha(idea_text),
    )
    llm_called = False
    run_called = False

    def boom_factory():
        nonlocal llm_called
        llm_called = True
        raise AssertionError("LLM must not be called")

    def fake_run(*args, **kwargs):  # noqa: ANN002, ANN003
        nonlocal run_called
        run_called = True
        raise AssertionError("run_fn must not be called")

    with pytest.raises(ValueError, match=path_fragment) as excinfo:
        screen(
            idea,
            chat_factory=boom_factory,
            run_fn=fake_run,
            runs_dir=runs_dir,
        )
    assert path_fragment in str(excinfo.value)
    assert llm_called is False
    assert run_called is False

    monkeypatch.setattr(screen_mod, "get_runs_dir", lambda: runs_dir)
    assert main(["--idea", idea]) == 2
    assert llm_called is False
    assert run_called is False


def test_corrupt_lab_meta_exit_2(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    idea = "screen-meta-corrupt"
    runs_dir = tmp_path / "runs"
    bad = runs_dir / "corrupt_run"
    bad.mkdir(parents=True)
    (bad / "lab_meta.json").write_text("{not-json", encoding="utf-8")
    _assert_fail_closed_before_llm_and_run(
        tmp_path,
        monkeypatch,
        idea,
        runs_dir,
        path_fragment=str(bad),
    )


def test_lab_meta_missing_codes_exit_2(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    idea = "screen-meta-codes"
    runs_dir = tmp_path / "runs"
    bad = runs_dir / "missing_codes"
    bad.mkdir(parents=True)
    (bad / "lab_meta.json").write_text(
        json.dumps(
            {
                "idea": idea,
                "strategy_sha256": "a" * 64,
                "created_at_utc": "2020-01-01T00:00:00Z",
            }
        )
        + "\n",
        encoding="utf-8",
    )
    _assert_fail_closed_before_llm_and_run(
        tmp_path,
        monkeypatch,
        idea,
        runs_dir,
        path_fragment=str(bad),
    )


def test_lab_meta_missing_strategy_sha_exit_2(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    idea = "screen-meta-sha"
    runs_dir = tmp_path / "runs"
    bad = runs_dir / "missing_sha"
    bad.mkdir(parents=True)
    (bad / "lab_meta.json").write_text(
        json.dumps(
            {
                "idea": idea,
                "codes": ["BTC-USDT"],
                "created_at_utc": "2020-01-01T00:00:00Z",
            }
        )
        + "\n",
        encoding="utf-8",
    )
    _assert_fail_closed_before_llm_and_run(
        tmp_path,
        monkeypatch,
        idea,
        runs_dir,
        path_fragment=str(bad),
    )


def test_run_dir_without_lab_meta_is_skipped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    idea = "screen-meta-skip"
    idea_text = "stable\n"
    _prepare_idea(
        tmp_path,
        monkeypatch,
        idea,
        idea_text=idea_text,
        strategy=_GOOD_STRATEGY,
        draft_log_success_sha=_sha(idea_text),
    )
    runs_dir = tmp_path / "runs"
    orphan = runs_dir / "not_a_lab_trial"
    orphan.mkdir(parents=True)
    (orphan / "readme.txt").write_text("ignore me\n", encoding="utf-8")
    run_calls: list[int] = []

    def boom_factory():
        raise AssertionError("LLM must not be called")

    def fake_run(strategy_path, codes, **kwargs):  # noqa: ANN001, ANN003
        run_calls.append(1)
        run_dir = runs_dir / "ok"
        run_dir.mkdir()
        return run_dir, _fake_card(run_dir, idea)

    screen(
        idea,
        chat_factory=boom_factory,
        run_fn=fake_run,
        runs_dir=runs_dir,
    )
    assert run_calls == [1]
