"""Tests for lab.screening.trials."""

from __future__ import annotations

import json
from pathlib import Path

from lab.screening.trials import (
    count_trials,
    count_trials_by_kind,
    list_trials,
    total_trials,
)


def _meta(
    run_dir: Path,
    *,
    idea: str | None,
    created: str,
    sha: str = "x",
    kind: str | None = None,
    omit_kind: bool = False,
) -> None:
    run_dir.mkdir(parents=True, exist_ok=True)
    payload: dict = {
        "created_at_utc": created,
        "strategy_sha256": sha,
        "repo_dirty": False,
    }
    if idea is not None:
        payload["idea"] = idea
    if not omit_kind and kind is not None:
        payload["kind"] = kind
    (run_dir / "lab_meta.json").write_text(json.dumps(payload), encoding="utf-8")


def test_trials_counts_and_unlabeled(tmp_path: Path) -> None:
    _meta(tmp_path / "a", idea="ma-cross", created="2026-01-01T00:00:00Z", omit_kind=True)
    _meta(tmp_path / "b", idea="ma-cross", created="2026-01-02T00:00:00Z", omit_kind=True)
    _meta(tmp_path / "c", idea=None, created="2026-01-03T00:00:00Z", omit_kind=True)
    (tmp_path / "c" / "lab_scorecard.json").write_text(
        json.dumps({"verdict": "PASS"}),
        encoding="utf-8",
    )
    (tmp_path / "noise").mkdir()
    (tmp_path / "noise" / "state.json").write_text("{}", encoding="utf-8")

    rows = list_trials(tmp_path)
    assert [r["run_id"] for r in rows] == ["a", "b", "c"]
    assert rows[0]["idea"] == "ma-cross"
    assert rows[0]["kind"] == "test"
    assert rows[2]["idea"] == "unlabeled"
    assert rows[2]["kind"] == "test"
    assert rows[2]["verdict"] == "PASS"
    assert rows[0]["verdict"] is None
    assert count_trials("ma-cross", runs_dir=tmp_path) == 2
    assert count_trials("unlabeled", runs_dir=tmp_path) == 1
    assert total_trials(runs_dir=tmp_path) == 3
    research, test = count_trials_by_kind(tmp_path)
    assert research == 0
    assert test == 3
