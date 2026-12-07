"""Tests for lab.screening.draft (ChatLLM monkeypatched; no network)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from lab.screening import draft as draft_mod
from lab.screening.draft import draft_strategy, extract_python_block, main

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
    def __init__(self, content: str, usage: dict[str, Any] | None = None) -> None:
        self.content = content
        self.usage_metadata = usage or {
            "input_tokens": 1,
            "output_tokens": 2,
            "total_tokens": 3,
        }


class _FakeLLM:
    def __init__(self, replies: list[str], captured: list[list[dict[str, str]]]) -> None:
        self.model_name = "fake-model"
        self._replies = list(replies)
        self._captured = captured

    def chat(self, messages, tools=None):  # noqa: ANN001
        assert tools is None
        self._captured.append([dict(m) for m in messages])
        if not self._replies:
            raise AssertionError("no fake replies left")
        return _FakeResponse(self._replies.pop(0))


def _wrap(code: str, preamble: str = "") -> str:
    return f"{preamble}```python\n{code.rstrip()}\n```"


def _prepare_idea(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, idea: str, *, existing: bool = False
) -> Path:
    idea_dir = tmp_path / "lab" / "strategies" / idea
    idea_dir.mkdir(parents=True)
    idea_dir.joinpath("idea.md").write_text("ma idea text\n", encoding="utf-8")
    if existing:
        idea_dir.joinpath("signal_engine.py").write_text("# existing\n", encoding="utf-8")
    monkeypatch.setattr(draft_mod, "_REPO_ROOT", tmp_path)
    monkeypatch.setattr(draft_mod, "_SYSTEM_PROMPT_PATH", tmp_path / "sys.md")
    (tmp_path / "sys.md").write_text("system prompt\n", encoding="utf-8")
    return idea_dir


def test_extract_python_block_with_surrounding_text() -> None:
    text = "Here you go:\n```python\nprint(1)\n```\nThanks"
    assert extract_python_block(text) == "print(1)\n"


def test_draft_good_response_writes_file_and_log(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    idea = "demo-good"
    idea_dir = _prepare_idea(tmp_path, monkeypatch, idea)
    captured: list[list[dict[str, str]]] = []
    path = draft_strategy(
        idea,
        chat_factory=lambda: _FakeLLM([_wrap(_GOOD_STRATEGY)], captured),
    )
    assert path.is_file()
    assert "SignalEngine" in path.read_text(encoding="utf-8")
    log_lines = (idea_dir / "draft_log.jsonl").read_text(encoding="utf-8").strip().splitlines()
    assert len(log_lines) == 1
    entry = json.loads(log_lines[0])
    assert entry["outcome"] == "success"
    assert entry["attempt"] == 1
    assert entry["model"] == "fake-model"
    assert entry["usage_metadata"]["total_tokens"] == 3


def test_draft_bad_then_good_retries_with_error_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    idea = "demo-retry"
    _prepare_idea(tmp_path, monkeypatch, idea)
    bad = _wrap(
        "import requests\nclass SignalEngine:\n    def generate(self, data_map):\n        return {}\n"
    )
    good = _wrap(_GOOD_STRATEGY)
    captured: list[list[dict[str, str]]] = []
    path = draft_strategy(
        idea,
        chat_factory=lambda: _FakeLLM([bad, good], captured),
    )
    assert path.is_file()
    assert len(captured) == 2
    retry_user = captured[1][-1]["content"]
    assert "disallowed import" in retry_user or "codecheck failed" in retry_user
    assert "2000-01-01" not in retry_user
    for token in ("99.", "100.", "101.", "98."):
        assert token not in retry_user


def test_draft_three_bad_exit_1_no_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    idea = "demo-fail"
    idea_dir = _prepare_idea(tmp_path, monkeypatch, idea)
    bad = _wrap("class NotEngine:\n    pass\n")
    captured: list[list[dict[str, str]]] = []

    def factory() -> _FakeLLM:
        return _FakeLLM([bad, bad, bad], captured)

    monkeypatch.setattr(draft_mod, "draft_strategy", draft_strategy)
    monkeypatch.setattr(
        draft_mod,
        "ChatLLM",
        lambda **kwargs: factory(),
    )
    # Patch factory inside draft_strategy by wrapping draft_strategy call via main
    # using chat_factory through a thin monkeypatch of draft_strategy's default.
    original = draft_mod.draft_strategy

    def wrapped(idea_arg: str, *, force: bool = False, chat_factory=None):  # noqa: ANN001
        return original(idea_arg, force=force, chat_factory=factory)

    monkeypatch.setattr(draft_mod, "draft_strategy", wrapped)
    assert main(["--idea", idea]) == 1
    assert not (idea_dir / "signal_engine.py").exists()
    assert len(captured) == 3


def test_draft_existing_file_without_force_exit_2(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    idea = "demo-exists"
    _prepare_idea(tmp_path, monkeypatch, idea, existing=True)
    assert main(["--idea", idea]) == 2
