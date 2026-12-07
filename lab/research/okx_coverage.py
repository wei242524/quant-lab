"""Probe OKX daily coverage for CMC Top-30 (2017-12-31) names.

Uses the same upstream OKX loader as the backtest engine. Requests stay inside
the screening zone (end_date capped at 2022-12-30). Does not invent alternate
OKX tickers when a CMC symbol is missing.
"""

from __future__ import annotations

import argparse
import csv
import os
import sys
from dataclasses import dataclass
from pathlib import Path

import pandas as pd

_REPO_ROOT = Path(__file__).resolve().parents[2]
_AGENT_ROOT = _REPO_ROOT / "agent"
if str(_AGENT_ROOT) not in sys.path:
    sys.path.insert(0, str(_AGENT_ROOT))
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

# The registered OKX loader is wrapped by the data gateway (same as backtests).
# Defaults (source 6s / request 15s) are too tight for multi-year history walks
# and mark missing instruments as gateway timeouts. Use the schema maxima so
# each symbol gets a fair attempt without editing upstream code or .env files.
os.environ.setdefault("VIBE_GATEWAY_SOURCE_TIMEOUT", "30")
os.environ.setdefault("VIBE_GATEWAY_REQUEST_TIMEOUT", "60")

from backtest.loaders.okx import DataLoader  # noqa: E402
# Screening-zone hard cap (project rules): never request bars after this date.
_MAX_END_DATE = "2022-12-30"
_DEFAULT_START = "2018-01-01"
_DEFAULT_END = "2022-12-30"
_DEFAULT_UNIVERSE = _REPO_ROOT / "lab" / "data" / "cmc_top30_20171231.csv"
_DEFAULT_OUT = _REPO_ROOT / "lab" / "research" / "okx_coverage_20171231.csv"

_STABLECOIN_NOTE_MARKERS = ("stablecoin",)


@dataclass(frozen=True)
class CoverageRow:
    symbol: str
    status: str
    first_bar: str
    last_bar: str
    n_bars: int
    expected_bars: int
    coverage: float | None
    error: str


def _is_excluded_stablecoin(note: str) -> bool:
    lowered = (note or "").casefold()
    return any(marker in lowered for marker in _STABLECOIN_NOTE_MARKERS)


def _expected_daily_bars(start_date: str, end_date: str) -> int:
    idx = pd.date_range(start=start_date, end=end_date, freq="D")
    return int(len(idx))


def _load_symbols(universe_path: Path) -> list[str]:
    symbols: list[str] = []
    with universe_path.open(encoding="utf-8", newline="") as fh:
        reader = csv.DictReader(fh)
        required = {"rank", "name", "symbol", "rank_inferred", "note"}
        if reader.fieldnames is None or required - set(reader.fieldnames):
            raise ValueError(
                f"{universe_path} missing required columns; need {sorted(required)}"
            )
        for row in reader:
            symbol = (row.get("symbol") or "").strip().upper()
            if not symbol:
                continue
            if _is_excluded_stablecoin(row.get("note") or ""):
                continue
            symbols.append(symbol)
    if not symbols:
        raise ValueError(f"no non-stablecoin symbols found in {universe_path}")
    return symbols


def _bar_date_str(ts: pd.Timestamp) -> str:
    return pd.Timestamp(ts).strftime("%Y-%m-%d")


def probe_symbol(
    loader: DataLoader,
    symbol: str,
    *,
    start_date: str,
    end_date: str,
    expected_bars: int,
) -> CoverageRow:
    """Fetch one SYMBOL-USDT series via the upstream OKX loader."""
    inst = f"{symbol}-USDT"
    try:
        frames = loader.fetch([inst], start_date, end_date, interval="1D")
    except Exception as exc:  # noqa: BLE001 — report per-symbol failures
        return CoverageRow(
            symbol=symbol,
            status="error",
            first_bar="",
            last_bar="",
            n_bars=0,
            expected_bars=expected_bars,
            coverage=None,
            error=str(exc),
        )

    frame = frames.get(inst) if isinstance(frames, dict) else None
    if frame is None or getattr(frame, "empty", True):
        return CoverageRow(
            symbol=symbol,
            status="no_data",
            first_bar="",
            last_bar="",
            n_bars=0,
            expected_bars=expected_bars,
            coverage=0.0,
            error="",
        )

    # Keep only bars whose calendar date falls inside the requested window.
    index = pd.DatetimeIndex(frame.index)
    if index.tz is not None:
        index = index.tz_convert("UTC").tz_localize(None)
    dates = index.normalize()
    start_ts = pd.Timestamp(start_date)
    end_ts = pd.Timestamp(end_date)
    mask = (dates >= start_ts) & (dates <= end_ts)
    clipped = frame.loc[mask]
    if clipped.empty:
        return CoverageRow(
            symbol=symbol,
            status="no_data",
            first_bar="",
            last_bar="",
            n_bars=0,
            expected_bars=expected_bars,
            coverage=0.0,
            error="loader returned bars outside requested window",
        )

    n_bars = int(len(clipped))
    coverage = n_bars / expected_bars if expected_bars else None
    clipped_dates = pd.DatetimeIndex(clipped.index)
    if clipped_dates.tz is not None:
        clipped_dates = clipped_dates.tz_convert("UTC").tz_localize(None)
    return CoverageRow(
        symbol=symbol,
        status="ok",
        first_bar=_bar_date_str(clipped_dates.min()),
        last_bar=_bar_date_str(clipped_dates.max()),
        n_bars=n_bars,
        expected_bars=expected_bars,
        coverage=coverage,
        error="",
    )


def _format_coverage(value: float | None) -> str:
    if value is None:
        return ""
    return f"{value:.6f}"


def _print_table(rows: list[CoverageRow]) -> None:
    headers = (
        "symbol",
        "status",
        "first_bar",
        "last_bar",
        "n_bars",
        "expected_bars",
        "coverage",
        "error",
    )
    table_rows = [
        [
            r.symbol,
            r.status,
            r.first_bar,
            r.last_bar,
            str(r.n_bars),
            str(r.expected_bars),
            _format_coverage(r.coverage),
            r.error,
        ]
        for r in rows
    ]
    widths = [len(h) for h in headers]
    for row in table_rows:
        for i, cell in enumerate(row):
            widths[i] = max(widths[i], len(cell))

    def fmt(cells: list[str]) -> str:
        return "  ".join(cell.ljust(widths[i]) for i, cell in enumerate(cells))

    print(fmt(list(headers)))
    print(fmt(["-" * w for w in widths]))
    for row in table_rows:
        print(fmt(row))


def _write_csv(path: Path, rows: list[CoverageRow]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="") as fh:
        writer = csv.DictWriter(
            fh,
            fieldnames=[
                "symbol",
                "status",
                "first_bar",
                "last_bar",
                "n_bars",
                "expected_bars",
                "coverage",
                "error",
            ],
        )
        writer.writeheader()
        for row in rows:
            writer.writerow(
                {
                    "symbol": row.symbol,
                    "status": row.status,
                    "first_bar": row.first_bar,
                    "last_bar": row.last_bar,
                    "n_bars": row.n_bars,
                    "expected_bars": row.expected_bars,
                    "coverage": _format_coverage(row.coverage),
                    "error": row.error,
                }
            )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--universe",
        type=Path,
        default=_DEFAULT_UNIVERSE,
        help="CMC universe CSV (default: lab/data/cmc_top30_20171231.csv)",
    )
    parser.add_argument(
        "--start-date",
        default=_DEFAULT_START,
        help=f"Inclusive start date (default {_DEFAULT_START})",
    )
    parser.add_argument(
        "--end-date",
        default=_DEFAULT_END,
        help=f"Inclusive end date (default {_DEFAULT_END}; capped at {_MAX_END_DATE})",
    )
    parser.add_argument(
        "--out",
        type=Path,
        default=_DEFAULT_OUT,
        help="Output CSV path",
    )
    args = parser.parse_args(argv)

    start_date = args.start_date
    end_date = args.end_date
    if end_date > _MAX_END_DATE:
        raise SystemExit(
            f"end_date {end_date!r} exceeds screening-zone cap {_MAX_END_DATE!r}"
        )
    if start_date > end_date:
        raise SystemExit(f"start_date {start_date!r} must be <= end_date {end_date!r}")

    symbols = _load_symbols(args.universe)
    expected_bars = _expected_daily_bars(start_date, end_date)
    loader = DataLoader()

    rows: list[CoverageRow] = []
    for symbol in symbols:
        print(f"fetching {symbol}-USDT ...", flush=True)
        rows.append(
            probe_symbol(
                loader,
                symbol,
                start_date=start_date,
                end_date=end_date,
                expected_bars=expected_bars,
            )
        )

    print()
    _print_table(rows)
    _write_csv(args.out, rows)
    print(f"\nWrote {args.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
