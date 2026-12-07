"""Deterministic screening runner: strategy file in, gated backtest out."""

from __future__ import annotations

import argparse
import hashlib
import json
import subprocess
import sys
from dataclasses import asdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from src.config.accessor import get_env_config
from src.config.paths import get_runs_dir
from src.core.state import RunStateStore
from src.tools.backtest_tool import run_backtest
from src.tools.path_utils import FileRoots

from lab.screening.gate import GateResult, check_run
from lab.screening.policy import SCREENING, ScreeningPolicy


def build_config(
    policy: ScreeningPolicy,
    codes: list[str],
    start_date: str | None = None,
    evaluation_start_date: str | None = None,
) -> dict[str, Any]:
    """Build a screening-zone backtest config. ``end_date`` always comes from policy."""
    if not codes:
        raise ValueError("codes must be a non-empty list")
    start = start_date or policy.default_start_date
    evaluation_start = evaluation_start_date or policy.default_evaluation_start_date
    if evaluation_start < start:
        raise ValueError(
            f"evaluation_start_date {evaluation_start!r} must be >= start_date {start!r}"
        )
    fee = policy.fee_per_side
    return {
        "source": policy.source,
        "codes": list(codes),
        "start_date": start,
        "end_date": policy.end_date,
        "evaluation_start_date": evaluation_start,
        "interval": policy.interval,
        "initial_cash": policy.initial_cash,
        "maker_rate": fee,
        "taker_rate": fee,
        "commission": fee,
        "slippage": policy.slippage,
        "benchmark": policy.benchmark,
    }


def _policy_as_dict(policy: ScreeningPolicy) -> dict[str, Any]:
    payload = asdict(policy)
    for key, value in list(payload.items()):
        if isinstance(value, datetime):
            payload[key] = value.isoformat()
        elif isinstance(value, tuple):
            payload[key] = list(value)
    return payload


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _repo_root() -> Path:
    return Path(__file__).resolve().parents[2]


def _git_snapshot(repo: Path) -> tuple[str | None, bool]:
    try:
        commit = subprocess.check_output(
            ["git", "-C", str(repo), "rev-parse", "HEAD"],
            stderr=subprocess.DEVNULL,
            text=True,
        ).strip()
    except (OSError, subprocess.CalledProcessError):
        commit = None
    try:
        porcelain = subprocess.check_output(
            ["git", "-C", str(repo), "status", "--porcelain"],
            stderr=subprocess.DEVNULL,
            text=True,
        )
        dirty = bool(porcelain.strip())
    except (OSError, subprocess.CalledProcessError):
        dirty = True
    return commit, dirty


def run_screening(
    strategy_path: Path,
    codes: list[str],
    start_date: str | None = None,
    evaluation_start_date: str | None = None,
    policy: ScreeningPolicy = SCREENING,
) -> tuple[Path, GateResult]:
    """Create a normal run dir, execute the backtest, and gate the artifacts."""
    strategy_path = Path(strategy_path).expanduser().resolve()
    if not strategy_path.is_file():
        raise ValueError(f"strategy file does not exist: {strategy_path}")
    if strategy_path.suffix != ".py":
        raise ValueError(f"strategy file must be a .py file: {strategy_path}")

    config = build_config(
        policy,
        codes,
        start_date=start_date,
        evaluation_start_date=evaluation_start_date,
    )
    runs_dir = get_runs_dir()
    runs_dir.mkdir(parents=True, exist_ok=True)
    run_dir = RunStateStore().create_run_dir(runs_dir)

    (run_dir / "config.json").write_text(
        json.dumps(config, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    strategy_bytes = strategy_path.read_bytes()
    (run_dir / "code" / "signal_engine.py").write_bytes(strategy_bytes)

    strategy_sha = hashlib.sha256(strategy_bytes).hexdigest()
    commit, dirty = _git_snapshot(_repo_root())
    meta = {
        "strategy_path": str(strategy_path),
        "strategy_sha256": strategy_sha,
        "policy": _policy_as_dict(policy),
        "repo_git_commit": commit,
        "repo_dirty": dirty,
        "created_at_utc": datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z"),
        "codes": list(codes),
        "start_date": config["start_date"],
        "evaluation_start_date": config["evaluation_start_date"],
        "end_date": config["end_date"],
    }
    (run_dir / "lab_meta.json").write_text(
        json.dumps(meta, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )

    roots = FileRoots.from_config(get_env_config().api)
    run_backtest(str(run_dir), roots=roots)

    gate = check_run(run_dir, policy)
    (run_dir / "lab_gate.json").write_text(
        json.dumps(gate.to_dict(), indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    return run_dir, gate


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m lab.screening.run",
        description="Deterministic screening-zone backtest (no LLM).",
    )
    parser.add_argument("--strategy", required=True, type=Path, help="Path to SignalEngine .py")
    parser.add_argument(
        "--codes",
        nargs="+",
        required=True,
        help="Instrument codes, e.g. BTC-USDT",
    )
    parser.add_argument("--start-date", default=None, help="Override data start date (YYYY-MM-DD)")
    parser.add_argument(
        "--evaluation-start-date",
        default=None,
        help="Override evaluation start date (YYYY-MM-DD)",
    )
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        code = exc.code if isinstance(exc.code, int) else 2
        return 2 if code else 0

    try:
        run_dir, gate = run_screening(
            args.strategy,
            args.codes,
            start_date=args.start_date,
            evaluation_start_date=args.evaluation_start_date,
        )
    except ValueError as exc:
        print(json.dumps({"error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 2
    except Exception as exc:  # noqa: BLE001 — surface unexpected setup failures as bad args/void
        print(json.dumps({"error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 2

    print(str(run_dir))
    print(json.dumps(gate.to_dict(), indent=2, ensure_ascii=False))
    return 0 if gate.passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
