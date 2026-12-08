"""One-command screening: draft if needed, then run_screening."""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
from pathlib import Path
from typing import Any, Callable

from src.config.paths import get_runs_dir

from lab.screening.draft import draft_strategy
from lab.screening.policy import SCREENING, ScreeningPolicy
from lab.screening.run import TrialFailed, run_screening, validate_idea
from lab.screening.scorecard import Scorecard, verdict_exit_code
from lab.screening.trial_guard import (
    TrialRefused,
    collect_idea_fingerprints,
)

_REPO_ROOT = Path(__file__).resolve().parents[2]

RunFn = Callable[..., tuple[Path, Scorecard, int]]


def _idea_dir(idea: str) -> Path:
    return _REPO_ROOT / "lab" / "strategies" / idea


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def load_codes(path: Path) -> list[str]:
    """Load instrument codes from codes.txt (sorted, unique, non-empty)."""
    if not path.is_file():
        raise ValueError(f"codes.txt not found: {path}")
    codes: list[str] = []
    seen: set[str] = set()
    for lineno, raw in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line in seen:
            raise ValueError(f"duplicate code in codes.txt line {lineno}: {line}")
        seen.add(line)
        codes.append(line)
    if not codes:
        raise ValueError(f"codes.txt is empty: {path}")
    return sorted(codes)


def last_successful_idea_md_sha256(draft_log: Path) -> str | None:
    """Return idea_md_sha256 from the last draft_log entry with outcome == success."""
    if not draft_log.is_file():
        return None
    last: str | None = None
    try:
        lines = draft_log.read_text(encoding="utf-8").splitlines()
    except OSError:
        return None
    for line in lines:
        line = line.strip()
        if not line:
            continue
        try:
            entry = json.loads(line)
        except json.JSONDecodeError:
            continue
        if entry.get("outcome") == "success":
            sha = entry.get("idea_md_sha256")
            if isinstance(sha, str) and sha:
                last = sha
    return last


def _needs_draft(idea_dir: Path, *, redraft: bool) -> bool:
    strategy_path = idea_dir / "signal_engine.py"
    if not strategy_path.is_file():
        return True
    if redraft:
        return True
    idea_path = idea_dir / "idea.md"
    idea_sha = _sha256_text(idea_path.read_text(encoding="utf-8"))
    last_sha = last_successful_idea_md_sha256(idea_dir / "draft_log.jsonl")
    return last_sha != idea_sha


def screen(
    idea: str,
    *,
    redraft: bool = False,
    verbose: bool = False,
    chat_factory: Any | None = None,
    run_fn: RunFn = run_screening,
    runs_dir: Path | None = None,
    policy: ScreeningPolicy = SCREENING,
) -> tuple[Path, Scorecard, int]:
    """Draft if needed, then run a screening trial. Returns (run_dir, card, config_index)."""
    idea = validate_idea(idea)
    idea_dir = _idea_dir(idea)
    idea_path = idea_dir / "idea.md"
    if not idea_path.is_file():
        raise ValueError(f"idea.md not found: {idea_path}")

    codes = load_codes(idea_dir / "codes.txt")
    root = Path(runs_dir) if runs_dir is not None else get_runs_dir()
    # Fail-closed inventory + early cap check before any LLM call (cost).
    existing_ordered = collect_idea_fingerprints(idea, root, policy)
    max_configs = policy.max_configs_per_idea

    drafting = _needs_draft(idea_dir, redraft=redraft)
    if drafting and len(existing_ordered) >= max_configs:
        raise TrialRefused(
            f"config cap reached for idea {idea!r}: "
            f"{len(existing_ordered)}/{max_configs} distinct configs already exist"
        )

    if drafting:
        draft_strategy(idea, force=True, chat_factory=chat_factory)

    strategy_path = idea_dir / "signal_engine.py"
    if not strategy_path.is_file():
        raise ValueError(f"signal_engine.py missing after draft: {strategy_path}")

    # Cap / record checks for the concrete strategy are enforced inside run_fn
    # (run_screening -> check_new_trial), the single choke point for new trials.
    run_dir, card, config_index = run_fn(
        strategy_path,
        codes,
        idea=idea,
        policy=policy,
        runs_dir=root,
        echo=verbose,
    )
    return run_dir, card, config_index


def _format_summary(card: Scorecard, idea: str, config_index: int, max_configs: int) -> str:
    strat_sharpe = card.strategy.get("sharpe")
    bench_sharpe = card.benchmark.get("sharpe")
    line = (
        f"{card.verdict} {idea} config {config_index}/{max_configs} "
        f"sharpe {strat_sharpe} vs BTC {bench_sharpe} "
        f"round_trips {card.round_trips}"
    )
    if card.verdict == "PASS":
        line += " code_review=PENDING"
    return line


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m lab.screening.screen",
        description="One-command screening: draft if needed, then run_screening.",
    )
    parser.add_argument("--idea", required=True, help="Idea slug: [a-z0-9-]+")
    parser.add_argument(
        "--redraft",
        action="store_true",
        help="Force a new LLM draft even when idea.md is unchanged",
    )
    parser.add_argument(
        "--verbose",
        action="store_true",
        help="Echo runner output and print the scorecard JSON",
    )
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        code = exc.code if isinstance(exc.code, int) else 2
        return 2 if code else 0

    try:
        validate_idea(args.idea)
        run_dir, card, config_index = screen(
            args.idea, redraft=args.redraft, verbose=args.verbose
        )
    except (ValueError, TrialRefused) as exc:
        print(json.dumps({"error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 2
    except TrialFailed as exc:
        print(str(exc.run_dir))
        print(json.dumps({"error": str(exc.cause)}, ensure_ascii=False), file=sys.stderr)
        return 1
    except Exception as exc:  # noqa: BLE001 — draft/runtime failures refuse with exit 2
        print(json.dumps({"error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 2

    print(str(run_dir))
    print(
        _format_summary(
            card,
            args.idea,
            config_index,
            SCREENING.max_configs_per_idea,
        )
    )
    if args.verbose:
        print(json.dumps(card.to_dict(), indent=2, ensure_ascii=False))
    return verdict_exit_code(card.verdict)


if __name__ == "__main__":
    raise SystemExit(main())
