"""Read-only fill inspector for hold-mode rotation runs.

Checks that a run never holds more than N symbols at once and that every fill
is a full open (0 -> non-zero) or a full close (-> 0), never a partial resize.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections import Counter
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

_POSITION_EPS = 1e-12


@dataclass
class InspectResult:
    run_dir: str
    max_holdings_limit: int
    fills_path: str
    fill_count: int
    reason_counts: dict[str, int]
    action_counts: dict[str, int]
    max_holdings: int
    first_fill_date_by_symbol: dict[str, str]
    partial_resizes: list[dict[str, Any]] = field(default_factory=list)
    ok: bool = False

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _load_fills(run_dir: Path) -> tuple[Path, list[dict[str, Any]]]:
    """Load fills the same way gate.py does: artifacts/fills.jsonl, one JSON object per line."""
    fills_path = run_dir / "artifacts" / "fills.jsonl"
    if not fills_path.is_file():
        raise FileNotFoundError(f"fills.jsonl is missing: {fills_path}")
    fills: list[dict[str, Any]] = []
    with fills_path.open(encoding="utf-8") as handle:
        for line_no, line in enumerate(handle, start=1):
            line = line.strip()
            if not line:
                continue
            try:
                payload = json.loads(line)
            except json.JSONDecodeError as exc:
                raise ValueError(f"invalid JSON on fills.jsonl line {line_no}: {exc}") from exc
            if not isinstance(payload, dict):
                raise ValueError(f"fills.jsonl line {line_no} is not a JSON object")
            fills.append(payload)
    return fills_path, fills


def _is_flat(qty: float) -> bool:
    return abs(qty) <= _POSITION_EPS


def inspect_fills(run_dir: Path, max_holdings: int) -> InspectResult:
    """Inspect a run's fills against a max-holdings / no-partial-resize policy."""
    if max_holdings <= 0:
        raise ValueError(f"max_holdings must be positive, got {max_holdings}")

    run_dir = Path(run_dir)
    fills_path, fills = _load_fills(run_dir)

    reason_counts: Counter[str] = Counter()
    action_counts: Counter[str] = Counter()
    positions: dict[str, float] = {}
    first_fill_date_by_symbol: dict[str, str] = {}
    partial_resizes: list[dict[str, Any]] = []
    max_held = 0

    for line_no, fill in enumerate(fills, start=1):
        symbol = str(fill.get("symbol", ""))
        reason = fill.get("reason")
        action = fill.get("action")
        reason_counts[str(reason)] += 1
        action_counts[str(action)] += 1

        if "signed_quantity" not in fill:
            raise ValueError(f"fills.jsonl line {line_no} missing signed_quantity")
        delta = float(fill["signed_quantity"])
        before = positions.get(symbol, 0.0)
        after = before + delta
        if _is_flat(after):
            after = 0.0

        if symbol and symbol not in first_fill_date_by_symbol:
            first_fill_date_by_symbol[symbol] = str(fill.get("timestamp", ""))

        full_open = _is_flat(before) and not _is_flat(after)
        full_close = (not _is_flat(before)) and _is_flat(after)
        if not (full_open or full_close):
            partial_resizes.append(
                {
                    "line": line_no,
                    "symbol": symbol,
                    "timestamp": fill.get("timestamp"),
                    "action": action,
                    "reason": reason,
                    "signed_quantity": delta,
                    "position_before": before,
                    "position_after": after,
                }
            )

        positions[symbol] = after
        held = sum(1 for qty in positions.values() if not _is_flat(qty))
        if held > max_held:
            max_held = held

    ok = max_held <= max_holdings and len(partial_resizes) == 0
    return InspectResult(
        run_dir=str(run_dir),
        max_holdings_limit=max_holdings,
        fills_path=str(fills_path),
        fill_count=len(fills),
        reason_counts=dict(sorted(reason_counts.items())),
        action_counts=dict(sorted(action_counts.items())),
        max_holdings=max_held,
        first_fill_date_by_symbol=dict(sorted(first_fill_date_by_symbol.items())),
        partial_resizes=partial_resizes,
        ok=ok,
    )


def _print_report(result: InspectResult) -> None:
    print(f"run_dir: {result.run_dir}")
    print(f"fills: {result.fills_path} ({result.fill_count} fills)")
    print(f"reason counts: {result.reason_counts}")
    print(f"action counts: {result.action_counts}")
    print(
        f"max holdings: {result.max_holdings} "
        f"(limit {result.max_holdings_limit})"
    )
    print(f"first fill date by symbol: {result.first_fill_date_by_symbol}")
    if result.partial_resizes:
        print(f"partial resizes ({len(result.partial_resizes)}):")
        for item in result.partial_resizes:
            print(f"  {item}")
    else:
        print("partial resizes: none")
    print(f"ok: {result.ok}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=(
            "Inspect fills.jsonl for hold-mode rotation: max holdings and no partial resizes."
        )
    )
    parser.add_argument("run_dir", type=Path, help="Path to a backtest run directory")
    parser.add_argument(
        "--max-holdings",
        type=int,
        required=True,
        help="Maximum number of symbols allowed to be held at once (N)",
    )
    args = parser.parse_args(argv)

    try:
        result = inspect_fills(args.run_dir, args.max_holdings)
    except (OSError, ValueError, FileNotFoundError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1

    _print_report(result)
    return 0 if result.ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
