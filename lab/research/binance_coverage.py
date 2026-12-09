"""Binance Vision coverage check for CMC Top-30 (2017-12-31) non-stablecoins.

Criteria are fixed before seeing live results. Network calls are implemented
here but stage-1 tests exercise them only via mocks.
"""

from __future__ import annotations

import argparse
import csv
import re
import sys
from dataclasses import dataclass, field
from datetime import date as date_cls
from datetime import timedelta
from pathlib import Path
from typing import Callable, Iterable

from lab.research import binance_archive as ba
from lab.research.binance_archive import ArchiveError, parse_s3_list_xml

_REPO_ROOT = Path(__file__).resolve().parents[2]

# --- Fixed evaluation constants (do not tune after seeing live results) ---
A_MIN = 20  # of 29 non-stablecoins
B_MIN = 12  # of OKX no_data B-list
START_BY = "2018-01-31"
MAX_GAP_DAYS = 7
WINDOW_START = "2018-01-01"
WINDOW_END = "2022-12-30"
_QUOTES = ("USDT", "BTC")

_DEFAULT_UNIVERSE = _REPO_ROOT / "lab" / "data" / "cmc_top30_20171231.csv"
_DEFAULT_OKX_COVERAGE = _REPO_ROOT / "lab" / "research" / "okx_coverage_20171231.csv"
_DEFAULT_SYMBOL_MAP = _REPO_ROOT / "lab" / "research" / "binance_symbol_map.csv"
_DEFAULT_OUT = _REPO_ROOT / "lab" / "research" / "binance_coverage_20171231.csv"
_DEFAULT_CACHE = ba.default_cache_dir()

_WINDOW_MONTH_START = WINDOW_START[:7]  # YYYY-MM
_WINDOW_MONTH_END = WINDOW_END[:7]

_STABLECOIN_NOTE_MARKERS = ("stablecoin",)
# Retries live in binance_archive; re-export for existing tests.
_MAX_RETRIES = ba._MAX_RETRIES

_MAP_HEADER = (
    "cmc_rank",
    "cmc_symbol",
    "coin_name",
    "binance_base",
    "valid_from",
    "valid_to",
    "status",
    "note",
)
_MAP_STATUSES = frozenset({"mapped", "not_on_binance", "uncertain"})
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


class CoverageVoid(Exception):
    """Abort the whole coverage run as VOID."""


FetchBytes = Callable[[str], bytes]


@dataclass(frozen=True)
class SymbolMapRow:
    cmc_rank: int
    cmc_symbol: str
    coin_name: str
    binance_base: str
    valid_from: str
    valid_to: str
    status: str
    note: str


@dataclass
class CoinResult:
    cmc_symbol: str
    coin_name: str
    pairs_used: list[str] = field(default_factory=list)
    first_date: str = ""
    last_date: str = ""
    max_gap_days: int | None = None
    ended_early: bool = False
    covered: bool = False
    in_b_list: bool = False
    status: str = ""


def _is_excluded_stablecoin(note: str) -> bool:
    lowered = (note or "").casefold()
    return any(marker in lowered for marker in _STABLECOIN_NOTE_MARKERS)


def load_universe(universe_path: Path) -> list[tuple[str, str, int]]:
    """Return [(cmc_symbol, coin_name, rank), ...] excluding stablecoins."""
    rows: list[tuple[str, str, int]] = []
    with universe_path.open(encoding="utf-8", newline="") as fh:
        reader = csv.DictReader(fh)
        required = {"rank", "name", "symbol", "note"}
        if reader.fieldnames is None or required - set(reader.fieldnames):
            raise ValueError(
                f"{universe_path} missing required columns; need {sorted(required)}"
            )
        for row in reader:
            if _is_excluded_stablecoin(row.get("note") or ""):
                continue
            symbol = (row.get("symbol") or "").strip().upper()
            name = (row.get("name") or "").strip()
            if not symbol:
                continue
            rows.append((symbol, name, int(row["rank"])))
    if not rows:
        raise ValueError(f"no non-stablecoin symbols found in {universe_path}")
    return rows


def load_b_list(okx_coverage_path: Path) -> set[str]:
    """Coins with no OKX data: rows where status == 'no_data'."""
    out: set[str] = set()
    with okx_coverage_path.open(encoding="utf-8", newline="") as fh:
        reader = csv.DictReader(fh)
        if reader.fieldnames is None or "symbol" not in reader.fieldnames:
            raise ValueError(f"{okx_coverage_path} missing symbol column")
        if "status" not in reader.fieldnames:
            raise ValueError(f"{okx_coverage_path} missing status column")
        for row in reader:
            if (row.get("status") or "").strip() == "no_data":
                sym = (row.get("symbol") or "").strip().upper()
                if sym:
                    out.add(sym)
    return out


def _parse_map_date(raw: str, *, field: str, path: Path, line_no: int) -> str:
    value = (raw or "").strip()
    if not value:
        return ""
    if not _DATE_RE.fullmatch(value):
        raise ValueError(
            f"{path}:{line_no}: {field} must be empty or YYYY-MM-DD, got {raw!r}"
        )
    try:
        date_cls.fromisoformat(value)
    except ValueError as exc:
        raise ValueError(
            f"{path}:{line_no}: {field} is not a valid calendar date: {raw!r}"
        ) from exc
    return value


def load_symbol_map(
    path: Path,
    *,
    universe_path: Path = _DEFAULT_UNIVERSE,
) -> list[SymbolMapRow]:
    """Load and fail-closed validate the Binance symbol map (no network)."""
    universe = load_universe(universe_path)
    universe_by_symbol = {sym: rank for sym, _name, rank in universe}
    allowed_ranks = set(universe_by_symbol.values())

    rows: list[SymbolMapRow] = []
    with path.open(encoding="utf-8", newline="") as fh:
        reader = csv.reader(fh)
        try:
            header = next(reader)
        except StopIteration as exc:
            raise ValueError(f"{path} is empty") from exc
        if tuple(header) != _MAP_HEADER:
            raise ValueError(
                f"{path}: header must be exactly {list(_MAP_HEADER)}, got {header}"
            )
        for line_no, fields in enumerate(reader, start=2):
            if not fields or all(not (c or "").strip() for c in fields):
                continue
            if len(fields) != len(_MAP_HEADER):
                raise ValueError(
                    f"{path}:{line_no}: expected {len(_MAP_HEADER)} columns, "
                    f"got {len(fields)}"
                )
            (
                rank_raw,
                cmc_symbol_raw,
                coin_name,
                binance_base_raw,
                valid_from_raw,
                valid_to_raw,
                status_raw,
                note,
            ) = fields
            try:
                cmc_rank = int((rank_raw or "").strip())
            except ValueError as exc:
                raise ValueError(
                    f"{path}:{line_no}: cmc_rank must be an integer, got {rank_raw!r}"
                ) from exc
            if cmc_rank not in allowed_ranks:
                raise ValueError(
                    f"{path}:{line_no}: unknown cmc_rank {cmc_rank} "
                    f"(not in the {len(allowed_ranks)} CMC non-stablecoin ranks)"
                )
            cmc_symbol = (cmc_symbol_raw or "").strip().upper()
            if cmc_symbol not in universe_by_symbol:
                raise ValueError(
                    f"{path}:{line_no}: unknown cmc_symbol {cmc_symbol!r}"
                )
            if universe_by_symbol[cmc_symbol] != cmc_rank:
                raise ValueError(
                    f"{path}:{line_no}: cmc_rank {cmc_rank} does not match "
                    f"CMC symbol {cmc_symbol!r} (expected rank "
                    f"{universe_by_symbol[cmc_symbol]})"
                )
            status = (status_raw or "").strip()
            if status not in _MAP_STATUSES:
                raise ValueError(
                    f"{path}:{line_no}: status must be one of "
                    f"{sorted(_MAP_STATUSES)}, got {status_raw!r}"
                )
            binance_base = (binance_base_raw or "").strip().upper()
            if status == "mapped":
                if not binance_base:
                    raise ValueError(
                        f"{path}:{line_no}: mapped rows require non-empty binance_base"
                    )
            elif binance_base:
                raise ValueError(
                    f"{path}:{line_no}: {status} rows require empty binance_base, "
                    f"got {binance_base_raw!r}"
                )
            valid_from = _parse_map_date(
                valid_from_raw, field="valid_from", path=path, line_no=line_no
            )
            valid_to = _parse_map_date(
                valid_to_raw, field="valid_to", path=path, line_no=line_no
            )
            # Empty valid_from / valid_to mean window start / window end.
            effective_from = valid_from or WINDOW_START
            effective_to = valid_to or WINDOW_END
            if effective_from > effective_to:
                raise ValueError(
                    f"{path}:{line_no}: valid_from ({effective_from}) must be "
                    f"<= valid_to ({effective_to})"
                )
            rows.append(
                SymbolMapRow(
                    cmc_rank=cmc_rank,
                    cmc_symbol=cmc_symbol,
                    coin_name=(coin_name or "").strip(),
                    binance_base=binance_base,
                    valid_from=valid_from,
                    valid_to=valid_to,
                    status=status,
                    note=(note or "").strip(),
                )
            )

    present = {row.cmc_symbol for row in rows}
    missing = [sym for sym, _name, _rank in universe if sym not in present]
    if missing:
        raise ValueError(
            f"{path}: missing map rows for CMC coins: {', '.join(missing)}"
        )
    if not rows:
        raise ValueError(f"{path}: no data rows")
    return rows


def format_map_summary(rows: list[SymbolMapRow]) -> str:
    coins = len({row.cmc_symbol for row in rows})
    status_counts = {name: 0 for name in sorted(_MAP_STATUSES)}
    for row in rows:
        status_counts[row.status] = status_counts.get(row.status, 0) + 1
    parts = [
        f"coins={coins}",
        f"rows={len(rows)}",
        *(f"{name}={status_counts[name]}" for name in sorted(_MAP_STATUSES)),
    ]
    return " ".join(parts)


def _void_from_archive(exc: ArchiveError) -> CoverageVoid:
    return CoverageVoid(str(exc))


def default_fetch_bytes(url: str) -> bytes:
    """HTTP GET with retries; ArchiveError becomes CoverageVoid."""
    try:
        return ba.default_fetch_bytes(url)
    except ArchiveError as exc:
        raise _void_from_archive(exc) from exc


def filter_keys_to_window(keys: Iterable[str]) -> list[str]:
    """Keep only monthly zips whose YYYY-MM falls in the evaluation window."""
    return ba.filter_keys_to_month_range(keys, _WINDOW_MONTH_START, _WINDOW_MONTH_END)


def list_monthly_zip_keys(
    pair: str,
    *,
    fetch_bytes: FetchBytes = default_fetch_bytes,
    cache_dir: Path | None = None,
) -> list[str]:
    """List monthly 1d kline .zip keys for a spot pair (empty = no data).

    Only months inside the evaluation window (``WINDOW_START`` .. ``WINDOW_END``)
    are returned; later archive months (e.g. 2025 microsecond era) are ignored.
    When ``cache_dir`` is set, the full remote listing is stored for offline use.
    """
    try:
        return ba.list_monthly_zip_keys(
            pair,
            from_month=_WINDOW_MONTH_START,
            to_month=_WINDOW_MONTH_END,
            cache_dir=cache_dir,
            fetch_bytes=fetch_bytes,
        )
    except ArchiveError as exc:
        raise _void_from_archive(exc) from exc


def download_zip_verified(
    key: str,
    cache_dir: Path,
    *,
    fetch_bytes: FetchBytes = default_fetch_bytes,
) -> Path:
    """Download a monthly zip + CHECKSUM, verify sha256, cache under cache_dir."""
    try:
        return ba.download_zip_verified(key, cache_dir, fetch_bytes=fetch_bytes)
    except ArchiveError as exc:
        raise _void_from_archive(exc) from exc


def dates_from_monthly_zip(zip_path: Path) -> set[str]:
    """Read open_time dates from a monthly kline zip; non-ms units -> VOID."""
    try:
        parsed = ba.parse_monthly_kline_zip(zip_path)
    except ArchiveError as exc:
        raise _void_from_archive(exc) from exc
    if parsed.open_time_unit != "ms":
        raise CoverageVoid(
            "open time not in milliseconds for evaluation window: "
            f"detected {parsed.open_time_unit}"
        )
    return set(parsed.dates)


def _date_in_valid_window(date: str, valid_from: str, valid_to: str) -> bool:
    """Empty valid_from / valid_to mean WINDOW_START / WINDOW_END."""
    start = valid_from or WINDOW_START
    end = valid_to or WINDOW_END
    return start <= date <= end


def max_missing_run(dates: Iterable[str]) -> int:
    """Longest consecutive run of missing calendar days between first and last."""
    ordered = sorted(dates)
    if len(ordered) <= 1:
        return 0
    present = set(ordered)
    start = date_cls.fromisoformat(ordered[0])
    end = date_cls.fromisoformat(ordered[-1])
    longest = 0
    run = 0
    cur = start
    while cur <= end:
        if cur.isoformat() not in present:
            run += 1
            longest = max(longest, run)
        else:
            run = 0
        cur += timedelta(days=1)
    return longest


def evaluate_dates(dates: set[str]) -> tuple[bool, str, str, int, bool]:
    """Return (covered, first, last, max_gap_days, ended_early)."""
    if not dates:
        return False, "", "", 0, False
    windowed = {d for d in dates if WINDOW_START <= d <= WINDOW_END}
    if not windowed:
        return False, "", "", 0, False
    first = min(windowed)
    last = max(windowed)
    gap = max_missing_run(windowed)
    ended_early = last < WINDOW_END
    covered = first <= START_BY and gap <= MAX_GAP_DAYS
    return covered, first, last, gap, ended_early


def collect_coin_dates(
    map_rows: list[SymbolMapRow],
    *,
    cache_dir: Path,
    fetch_bytes: FetchBytes = default_fetch_bytes,
    list_keys: Callable[..., list[str]] | None = None,
    download_zip: Callable[..., Path] | None = None,
) -> tuple[set[str], list[str]]:
    """Union daily dates and list of pairs that contributed at least one day."""
    list_fn = list_keys or (
        lambda pair: list_monthly_zip_keys(
            pair, fetch_bytes=fetch_bytes, cache_dir=cache_dir
        )
    )
    dl_fn = download_zip or (
        lambda key, cdir: download_zip_verified(
            key, cdir, fetch_bytes=fetch_bytes
        )
    )
    dates: set[str] = set()
    pairs_used: list[str] = []
    for row in map_rows:
        if row.status != "mapped" or not row.binance_base:
            continue
        for quote in _QUOTES:
            pair = f"{row.binance_base}{quote}"
            keys = list_fn(pair)
            if not keys:
                continue
            pair_dates: set[str] = set()
            for key in keys:
                zip_path = dl_fn(key, cache_dir)
                for d in dates_from_monthly_zip(zip_path):
                    if not (WINDOW_START <= d <= WINDOW_END):
                        continue
                    if not _date_in_valid_window(d, row.valid_from, row.valid_to):
                        continue
                    pair_dates.add(d)
            if pair_dates:
                dates |= pair_dates
                if pair not in pairs_used:
                    pairs_used.append(pair)
    return dates, pairs_used


def assess_coin(
    cmc_symbol: str,
    coin_name: str,
    map_rows: list[SymbolMapRow],
    *,
    in_b_list: bool,
    cache_dir: Path,
    fetch_bytes: FetchBytes = default_fetch_bytes,
    list_keys: Callable[..., list[str]] | None = None,
    download_zip: Callable[..., Path] | None = None,
) -> CoinResult:
    statuses = {r.status for r in map_rows} if map_rows else set()
    if not map_rows or statuses <= {"not_on_binance", "uncertain"} or (
        "mapped" not in statuses
    ):
        # No usable mapped rows.
        status = (
            next(iter(statuses))
            if len(statuses) == 1
            else ("uncertain" if "uncertain" in statuses else "not_on_binance")
        )
        if not map_rows:
            status = "not_on_binance"
        return CoinResult(
            cmc_symbol=cmc_symbol,
            coin_name=coin_name,
            covered=False,
            in_b_list=in_b_list,
            status=status,
        )

    dates, pairs = collect_coin_dates(
        [r for r in map_rows if r.status == "mapped"],
        cache_dir=cache_dir,
        fetch_bytes=fetch_bytes,
        list_keys=list_keys,
        download_zip=download_zip,
    )
    covered, first, last, gap, ended_early = evaluate_dates(dates)
    return CoinResult(
        cmc_symbol=cmc_symbol,
        coin_name=coin_name,
        pairs_used=pairs,
        first_date=first,
        last_date=last,
        max_gap_days=gap if dates else None,
        ended_early=ended_early,
        covered=covered,
        in_b_list=in_b_list,
        status="mapped",
    )


def verdict_for(
    results: list[CoinResult],
    *,
    a_min: int = A_MIN,
    b_min: int = B_MIN,
) -> tuple[str, int, int, int, int]:
    """Return (verdict, covered_a, total_a, covered_b, total_b)."""
    total_a = len(results)
    covered_a = sum(1 for r in results if r.covered)
    b_rows = [r for r in results if r.in_b_list]
    total_b = len(b_rows)
    covered_b = sum(1 for r in b_rows if r.covered)

    by_sym = {r.cmc_symbol: r for r in results}
    for control in ("BTC", "ETH"):
        row = by_sym.get(control)
        if row is None or not row.covered:
            return "VOID", covered_a, total_a, covered_b, total_b

    if covered_a >= a_min and covered_b >= b_min:
        return "PASS", covered_a, total_a, covered_b, total_b
    return "FAIL", covered_a, total_a, covered_b, total_b


def write_coverage_csv(path: Path, results: list[CoinResult]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fieldnames = [
        "cmc_symbol",
        "coin_name",
        "pairs_used",
        "first_date",
        "last_date",
        "max_gap_days",
        "ended_early",
        "covered",
        "in_b_list",
        "status",
    ]
    with path.open("w", encoding="utf-8", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=fieldnames)
        writer.writeheader()
        for r in results:
            writer.writerow(
                {
                    "cmc_symbol": r.cmc_symbol,
                    "coin_name": r.coin_name,
                    "pairs_used": ";".join(r.pairs_used),
                    "first_date": r.first_date,
                    "last_date": r.last_date,
                    "max_gap_days": (
                        "" if r.max_gap_days is None else str(r.max_gap_days)
                    ),
                    "ended_early": str(r.ended_early).lower(),
                    "covered": str(r.covered).lower(),
                    "in_b_list": str(r.in_b_list).lower(),
                    "status": r.status,
                }
            )


def run_coverage(
    *,
    universe_path: Path = _DEFAULT_UNIVERSE,
    okx_coverage_path: Path = _DEFAULT_OKX_COVERAGE,
    symbol_map_path: Path = _DEFAULT_SYMBOL_MAP,
    out_path: Path = _DEFAULT_OUT,
    cache_dir: Path = _DEFAULT_CACHE,
    fetch_bytes: FetchBytes = default_fetch_bytes,
    list_keys: Callable[..., list[str]] | None = None,
    download_zip: Callable[..., Path] | None = None,
) -> tuple[str, list[CoinResult]]:
    universe = load_universe(universe_path)
    b_list = load_b_list(okx_coverage_path)
    # Validate the map before any network access.
    symbol_map = load_symbol_map(symbol_map_path, universe_path=universe_path)
    by_symbol: dict[str, list[SymbolMapRow]] = {}
    for row in symbol_map:
        by_symbol.setdefault(row.cmc_symbol, []).append(row)

    results: list[CoinResult] = []
    for cmc_symbol, coin_name, _rank in universe:
        results.append(
            assess_coin(
                cmc_symbol,
                coin_name,
                by_symbol.get(cmc_symbol, []),
                in_b_list=cmc_symbol in b_list,
                cache_dir=cache_dir,
                fetch_bytes=fetch_bytes,
                list_keys=list_keys,
                download_zip=download_zip,
            )
        )

    verdict, *_counts = verdict_for(results)
    write_coverage_csv(out_path, results)
    return verdict, results


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--universe", type=Path, default=_DEFAULT_UNIVERSE)
    parser.add_argument("--okx-coverage", type=Path, default=_DEFAULT_OKX_COVERAGE)
    parser.add_argument("--symbol-map", type=Path, default=_DEFAULT_SYMBOL_MAP)
    parser.add_argument("--out", type=Path, default=_DEFAULT_OUT)
    parser.add_argument("--cache-dir", type=Path, default=_DEFAULT_CACHE)
    parser.add_argument(
        "--check-map",
        action="store_true",
        help="Validate the symbol map and print a summary (no network)",
    )
    args = parser.parse_args(argv)

    if args.check_map:
        try:
            rows = load_symbol_map(
                args.symbol_map, universe_path=args.universe
            )
        except ValueError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 2
        print(format_map_summary(rows))
        return 0

    try:
        verdict, results = run_coverage(
            universe_path=args.universe,
            okx_coverage_path=args.okx_coverage,
            symbol_map_path=args.symbol_map,
            out_path=args.out,
            cache_dir=args.cache_dir,
        )
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    except CoverageVoid as exc:
        print(f"VOID: {exc}", file=sys.stderr)
        return 2

    _v, covered_a, total_a, covered_b, total_b = verdict_for(results)
    print(f"A {covered_a}/{total_a}  B {covered_b}/{total_b}  {verdict}")
    if verdict == "PASS":
        return 0
    if verdict == "FAIL":
        return 1
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
