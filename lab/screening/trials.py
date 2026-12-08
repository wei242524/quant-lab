"""Read-only index of screening trials under the runs directory."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

from src.config.paths import get_runs_dir

from lab.screening.policy import SCREENING, ScreeningPolicy, resolve_idea
from lab.screening.trial_guard import TrialRefused, resolve_kind_label


def list_trials(
    runs_dir: Path | None = None,
    policy: ScreeningPolicy = SCREENING,
) -> list[dict[str, Any]]:
    """Return one summary dict per run directory that contains lab_meta.json."""
    root = Path(runs_dir) if runs_dir is not None else get_runs_dir()
    if not root.is_dir():
        return []

    rows: list[dict[str, Any]] = []
    for path in sorted(root.iterdir()):
        if not path.is_dir():
            continue
        meta_path = path / "lab_meta.json"
        if not meta_path.is_file():
            continue
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if not isinstance(meta, dict):
            continue
        try:
            idea_s = resolve_idea(meta.get("idea"))
        except ValueError:
            continue
        try:
            kind = resolve_kind_label(meta, run_dir=path, policy=policy)
        except TrialRefused:
            kind = None
        verdict = None
        score_path = path / "lab_scorecard.json"
        if score_path.is_file():
            try:
                score = json.loads(score_path.read_text(encoding="utf-8"))
                raw = score.get("verdict")
                verdict = str(raw) if raw is not None else None
            except (OSError, json.JSONDecodeError):
                verdict = None
        rows.append(
            {
                "run_id": path.name,
                "created_at_utc": meta.get("created_at_utc"),
                "idea": idea_s,
                "kind": kind,
                "strategy_sha256": meta.get("strategy_sha256"),
                "repo_dirty": bool(meta.get("repo_dirty", False)),
                "verdict": verdict,
            }
        )

    rows.sort(key=lambda r: (r.get("created_at_utc") or "", r["run_id"]))
    return rows


def count_trials(idea: str, runs_dir: Path | None = None) -> int:
    label = resolve_idea(idea)
    return sum(1 for row in list_trials(runs_dir=runs_dir) if row["idea"] == label)


def total_trials(runs_dir: Path | None = None) -> int:
    return len(list_trials(runs_dir=runs_dir))


def count_trials_by_kind(
    runs_dir: Path | None = None,
    policy: ScreeningPolicy = SCREENING,
) -> tuple[int, int]:
    """Return ``(research_total, test_total)`` using resolved kinds."""
    research = 0
    test = 0
    for row in list_trials(runs_dir=runs_dir, policy=policy):
        if row["kind"] == "research":
            research += 1
        elif row["kind"] == "test":
            test += 1
    return research, test


def main(argv: list[str] | None = None) -> int:
    _ = argv  # CLI takes no arguments.
    rows = list_trials()
    if not rows:
        print("No screening trials found.")
        return 0

    headers = (
        "run_id",
        "created_at_utc",
        "idea",
        "kind",
        "verdict",
        "repo_dirty",
        "strategy_sha256",
    )
    widths = {h: len(h) for h in headers}
    for row in rows:
        for h in headers:
            widths[h] = max(widths[h], len(str(row.get(h))))

    def fmt(row: dict[str, Any]) -> str:
        return "  ".join(
            str(row.get(h) if row.get(h) is not None else "-").ljust(widths[h])
            for h in headers
        )

    print("  ".join(h.ljust(widths[h]) for h in headers))
    print("  ".join("-" * widths[h] for h in headers))
    for row in rows:
        print(fmt(row))

    totals: dict[str, int] = {}
    research = 0
    test = 0
    for row in rows:
        totals[row["idea"]] = totals.get(row["idea"], 0) + 1
        if row["kind"] == "research":
            research += 1
        elif row["kind"] == "test":
            test += 1
    print()
    print(f"research_trials={research}")
    print(f"test_trials={test}")
    for idea in sorted(totals):
        print(f"  {idea}: {totals[idea]}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
