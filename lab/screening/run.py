"""Deterministic screening runner: strategy file in, gated backtest out."""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import re
import subprocess
import sys
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import asdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, TextIO

from src.config.accessor import get_env_config
from src.config.paths import get_runs_dir
from src.core.state import RunStateStore
from src.tools.backtest_tool import run_backtest
from src.tools.path_utils import FileRoots

from lab.screening.gate import check_run
from lab.screening.policy import (
    SCREENING,
    ScreeningPolicy,
    idea_kind,
    verify_snapshot_manifest,
)
from lab.screening.preflight import preflight_strategy
from lab.screening.scorecard import Scorecard, score_run, verdict_exit_code
from lab.screening.trial_guard import TrialRefused, check_new_trial

_IDEA_RE = re.compile(r"^[a-z0-9-]+$")


class TrialFailed(Exception):
    """Raised when a screening trial fails after its run directory exists."""

    def __init__(self, run_dir: Path, cause: BaseException) -> None:
        self.run_dir = Path(run_dir)
        self.cause = cause
        super().__init__(str(cause))


def build_config(
    policy: ScreeningPolicy,
    codes: list[str],
) -> dict[str, Any]:
    """Build a screening-zone backtest config. Dates always come from policy."""
    if not codes:
        raise ValueError("codes must be a non-empty list")
    start = policy.default_start_date
    evaluation_start = policy.default_evaluation_start_date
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
        # Engine schema key (BacktestConfigSchema / BaseEngine.__init__).
        "position_adjustment": policy.position_adjustment,
        # Sealed Binance snapshot only — never the live ``binance`` / OKX loaders.
        "frozen_data_manifest": policy.snapshot_manifest,
    }


def validate_idea(idea: str) -> str:
    if not _IDEA_RE.fullmatch(idea):
        raise ValueError(
            f"invalid idea {idea!r}: use lowercase letters, digits, and hyphens only"
        )
    return idea


def _policy_as_dict(policy: ScreeningPolicy) -> dict[str, Any]:
    payload = asdict(policy)
    for key, value in list(payload.items()):
        if isinstance(value, datetime):
            payload[key] = value.isoformat()
        elif isinstance(value, tuple):
            payload[key] = list(value)
    return payload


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


class _TeeTextIO(io.TextIOBase):
    """Write the same text to a primary stream and a capture buffer."""

    def __init__(self, primary: TextIO, buffer: io.StringIO) -> None:
        super().__init__()
        self._primary = primary
        self._buffer = buffer

    def write(self, s: str) -> int:  # type: ignore[override]
        self._primary.write(s)
        self._buffer.write(s)
        return len(s)

    def flush(self) -> None:
        self._primary.flush()
        self._buffer.flush()

    @property
    def encoding(self) -> str:  # type: ignore[override]
        return getattr(self._primary, "encoding", "utf-8") or "utf-8"


def _run_backtest_capturing(
    run_dir: Path,
    *,
    roots: Any,
    echo: bool,
) -> str:
    """Call ``run_backtest``, always writing combined stdout/stderr to a log.

    Upstream ``Runner`` re-prints subprocess output in-process via Rich
    ``Console(stderr=True)`` (looks up ``sys.stderr`` at write time), so
    ``redirect_stdout`` / ``redirect_stderr`` capture it.
    """
    log_buf = io.StringIO()
    out_target: TextIO = _TeeTextIO(sys.stdout, log_buf) if echo else log_buf
    err_target: TextIO = _TeeTextIO(sys.stderr, log_buf) if echo else log_buf
    try:
        with redirect_stdout(out_target), redirect_stderr(err_target):
            return run_backtest(str(run_dir), roots=roots)
    finally:
        (run_dir / "runner_output.log").write_text(
            log_buf.getvalue(), encoding="utf-8"
        )


def run_screening(
    strategy_path: Path,
    codes: list[str],
    idea: str,
    policy: ScreeningPolicy = SCREENING,
    *,
    runs_dir: Path | None = None,
    echo: bool = False,
) -> tuple[Path, Scorecard, int]:
    """Create a normal run dir, execute the backtest, gate and score it.

    ``echo`` also mirrors ``run_backtest`` stdout/stderr to the terminal; the
    combined stream is always saved as ``<run_dir>/runner_output.log``.

    Returns:
        ``(run_dir, scorecard, config_index)`` where ``config_index`` is the
        1-based fingerprint index for this idea (k of max).
    """
    idea = validate_idea(idea)
    strategy_path = Path(strategy_path).expanduser().resolve()
    if not strategy_path.is_file():
        raise ValueError(f"strategy file does not exist: {strategy_path}")
    if strategy_path.suffix != ".py":
        raise ValueError(f"strategy file must be a .py file: {strategy_path}")

    strategy_text = strategy_path.read_text(encoding="utf-8")
    # Fail before trial_guard / create_run_dir so a load-format error cannot
    # spend a config slot (engine source + class checks + synthetic smoke).
    preflight_strategy(strategy_text)

    strategy_bytes = strategy_text.encode("utf-8")
    strategy_sha = hashlib.sha256(strategy_bytes).hexdigest()

    root = Path(runs_dir) if runs_dir is not None else get_runs_dir()
    config_index = check_new_trial(
        idea,
        strategy_sha,
        list(codes),
        root,
        policy,
    )

    config = build_config(policy, codes)
    # Refuse before create_run_dir so a drifted/missing snapshot cannot spend a slot.
    manifest_sha = verify_snapshot_manifest(policy)

    root.mkdir(parents=True, exist_ok=True)
    run_dir = RunStateStore().create_run_dir(root)

    try:
        (run_dir / "config.json").write_text(
            json.dumps(config, indent=2, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )
        (run_dir / "code" / "signal_engine.py").write_bytes(strategy_bytes)

        commit, dirty = _git_snapshot(_repo_root())
        meta = {
            "idea": idea,
            "kind": idea_kind(idea, policy),
            "strategy_path": str(strategy_path),
            "strategy_sha256": strategy_sha,
            "policy": _policy_as_dict(policy),
            "repo_git_commit": commit,
            "repo_dirty": dirty,
            "created_at_utc": datetime.now(timezone.utc)
            .replace(microsecond=0)
            .isoformat()
            .replace("+00:00", "Z"),
            "codes": list(codes),
            "start_date": config["start_date"],
            "evaluation_start_date": config["evaluation_start_date"],
            "end_date": config["end_date"],
            "frozen_data_manifest": config["frozen_data_manifest"],
            "snapshot_manifest_sha256": manifest_sha,
        }
        (run_dir / "lab_meta.json").write_text(
            json.dumps(meta, indent=2, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )

        roots = FileRoots.from_config(get_env_config().api)
        _run_backtest_capturing(run_dir, roots=roots, echo=echo)

        gate = check_run(run_dir, policy)
        (run_dir / "lab_gate.json").write_text(
            json.dumps(gate.to_dict(), indent=2, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )

        card = score_run(run_dir, policy)
        (run_dir / "lab_scorecard.json").write_text(
            json.dumps(card.to_dict(), indent=2, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )
        return run_dir, card, config_index
    except Exception as exc:
        raise TrialFailed(run_dir, exc) from exc


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m lab.screening.run",
        description="Deterministic screening-zone backtest (no LLM).",
    )
    parser.add_argument("--idea", required=True, help="Idea slug: [a-z0-9-]+")
    parser.add_argument("--strategy", required=True, type=Path, help="Path to SignalEngine .py")
    parser.add_argument(
        "--codes",
        nargs="+",
        required=True,
        help="Instrument codes, e.g. BTC-USDT",
    )
    parser.add_argument(
        "--verbose",
        action="store_true",
        help="Also echo backtest runner stdout/stderr to the terminal",
    )
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        code = exc.code if isinstance(exc.code, int) else 2
        return 2 if code else 0

    try:
        validate_idea(args.idea)
        run_dir, card, _config_index = run_screening(
            args.strategy,
            args.codes,
            idea=args.idea,
            echo=args.verbose,
        )
    except (ValueError, TrialRefused) as exc:
        print(json.dumps({"error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 2
    except TrialFailed as exc:
        print(str(exc.run_dir))
        print(json.dumps({"error": str(exc.cause)}, ensure_ascii=False), file=sys.stderr)
        return 1
    except Exception as exc:  # noqa: BLE001
        print(json.dumps({"error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 2

    print(str(run_dir))
    print(json.dumps(card.to_dict(), indent=2, ensure_ascii=False))
    return verdict_exit_code(card.verdict)


if __name__ == "__main__":
    raise SystemExit(main())
