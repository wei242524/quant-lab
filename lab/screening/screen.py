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

_REPO_ROOT = Path(__file__).resolve().parents[2]

RunFn = Callable[..., tuple[Path, Scorecard]]


def _idea_dir(idea: str) -> Path:
    return _REPO_ROOT / "lab" / "strategies" / idea


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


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


def config_fingerprint(strategy_sha256: str, codes: list[str]) -> str:
    """Hash strategy content id plus the sorted code list."""
    body = f"{strategy_sha256}\n" + "\n".join(sorted(codes))
    return _sha256_text(body)


def _fingerprint_from_meta(meta: dict[str, Any], *, run_dir: Path) -> str:
    """Build a fingerprint from lab_meta fields, or raise with the run dir path."""
    strategy_sha = meta.get("strategy_sha256")
    codes = meta.get("codes")
    if not isinstance(strategy_sha, str) or not strategy_sha:
        raise ValueError(
            f"lab_meta.json missing or invalid strategy_sha256 in run dir: {run_dir}"
        )
    if not isinstance(codes, list) or not codes:
        raise ValueError(
            f"lab_meta.json missing or invalid codes in run dir: {run_dir}"
        )
    if any(not isinstance(c, str) or not c for c in codes):
        raise ValueError(
            f"lab_meta.json missing or invalid codes in run dir: {run_dir}"
        )
    return config_fingerprint(strategy_sha, list(codes))


def collect_idea_fingerprints(
    idea: str,
    runs_dir: Path,
) -> list[str]:
    """Return unique fingerprints for an idea in first-seen order (all run dirs).

    Fail closed: unreadable or non-object lab_meta.json raises. Matching-idea
    metas with missing/invalid strategy_sha256 or codes also raise. Run dirs
    without lab_meta.json are skipped (not lab trials).
    """
    if not runs_dir.is_dir():
        return []
    rows: list[tuple[str, str, str]] = []
    for path in runs_dir.iterdir():
        if not path.is_dir():
            continue
        meta_path = path / "lab_meta.json"
        if not meta_path.is_file():
            continue
        try:
            raw = meta_path.read_text(encoding="utf-8")
            meta = json.loads(raw)
        except (OSError, json.JSONDecodeError) as exc:
            raise ValueError(
                f"unreadable or invalid lab_meta.json in run dir: {path}"
            ) from exc
        if not isinstance(meta, dict):
            raise ValueError(
                f"lab_meta.json is not a JSON object in run dir: {path}"
            )
        if str(meta.get("idea") or "").strip() != idea:
            continue
        fp = _fingerprint_from_meta(meta, run_dir=path)
        created = str(meta.get("created_at_utc") or "")
        rows.append((created, path.name, fp))
    rows.sort(key=lambda r: (r[0], r[1]))
    ordered: list[str] = []
    seen: set[str] = set()
    for _, _, fp in rows:
        if fp in seen:
            continue
        seen.add(fp)
        ordered.append(fp)
    return ordered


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
    existing_ordered = collect_idea_fingerprints(idea, root)
    existing = set(existing_ordered)
    max_configs = policy.max_configs_per_idea

    drafting = _needs_draft(idea_dir, redraft=redraft)
    if drafting and len(existing) >= max_configs:
        raise ValueError(
            f"config cap reached for idea {idea!r}: "
            f"{len(existing)}/{max_configs} distinct configs already exist"
        )

    if drafting:
        draft_strategy(idea, force=True, chat_factory=chat_factory)

    strategy_path = idea_dir / "signal_engine.py"
    if not strategy_path.is_file():
        raise ValueError(f"signal_engine.py missing after draft: {strategy_path}")

    strategy_sha = _sha256_bytes(strategy_path.read_bytes())
    fingerprint = config_fingerprint(strategy_sha, codes)
    if fingerprint not in existing and len(existing) >= max_configs:
        raise ValueError(
            f"config cap reached for idea {idea!r}: "
            f"{len(existing)}/{max_configs} distinct configs already exist"
        )

    run_dir, card = run_fn(
        strategy_path,
        codes,
        idea=idea,
        start_date=None,
        evaluation_start_date=None,
        policy=policy,
    )

    ordered = list(existing_ordered)
    if fingerprint not in ordered:
        ordered.append(fingerprint)
    config_index = ordered.index(fingerprint) + 1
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
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        code = exc.code if isinstance(exc.code, int) else 2
        return 2 if code else 0

    try:
        validate_idea(args.idea)
        run_dir, card, config_index = screen(args.idea, redraft=args.redraft)
    except ValueError as exc:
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
    print(json.dumps(card.to_dict(), indent=2, ensure_ascii=False))
    return verdict_exit_code(card.verdict)


if __name__ == "__main__":
    raise SystemExit(main())
