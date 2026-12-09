"""Deterministic Binance screening-zone snapshot builder (offline cache only).

Builds a frozen snapshot under ``~/.vibe-trading/runs/_snapshots/`` from the
local Binance archive cache. Never calls the network (``offline=True`` only).
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import io
import json
import math
import os
import re
import shutil
import sys
import zipfile
from dataclasses import dataclass, field
from datetime import date as date_cls
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Iterable

import pandas as pd

from lab.research import binance_archive as ba
from lab.research.binance_coverage import (
    SymbolMapRow,
    _DEFAULT_SYMBOL_MAP,
    _DEFAULT_UNIVERSE,
    load_symbol_map,
    load_universe,
)
from lab.screening.policy import SCREENING, ScreeningPolicy

BUILDER_NAME = "lab.research.binance_snapshot"
_SNAPSHOT_DIR_PREFIX = "binance_1d_"
_DEFAULT_SNAPSHOT_ROOT = Path.home() / ".vibe-trading" / "runs" / "_snapshots"
_DEFAULT_CORPORATE_ACTIONS = (
    Path(__file__).resolve().parents[2]
    / "lab"
    / "research"
    / "binance_corporate_actions.csv"
)
_CORPORATE_ACTIONS_HEADER = (
    "cmc_symbol",
    "kind",
    "last_pre_date",
    "reference_date",
    "kept_pair",
    "spun_off_pair",
    "note",
)
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_KNOWN_QUOTES = ("USDT", "BUSD", "USDC", "TUSD", "BTC", "ETH", "BNB", "BKRW")
_USD_STABLE_QUOTES = frozenset({"USDT", "BUSD", "USDC", "TUSD"})
_MS_PER_DAY = 86_400_000
_CONVERTED_HIGH_LOW_NOTE = (
    "max/min of converted open and close; intraday range not observable"
)


class SnapshotError(Exception):
    """Fail-closed snapshot build failure."""


@dataclass(frozen=True)
class CorporateAction:
    """One CSV row: ``spin_off`` (price-adjusting) or ``record_only`` (note only)."""

    cmc_symbol: str
    kind: str
    last_pre_date: str
    reference_date: str
    kept_pair: str
    spun_off_pair: str
    note: str


# Backward-compatible alias used by older call sites / tests.
SpinOffAction = CorporateAction


@dataclass(frozen=True)
class AppliedSpinOff:
    action: CorporateAction
    kept_open: float
    spun_off_open: float
    factor: float
    spun_off_quote: str


@dataclass(frozen=True)
class MixedBarRemoval:
    code: str
    cmc_symbol: str
    date: str
    reason: str = "corporate_action_mixed_bar"


@dataclass(frozen=True)
class RawBar:
    """One daily kline with quote volume and open/close times in milliseconds."""

    date: str
    open: float
    high: float
    low: float
    close: float
    quote_volume: float
    open_time_ms: int
    close_time_ms: int


@dataclass(frozen=True)
class BuiltRow:
    date: str
    open: float
    high: float
    low: float
    close: float
    volume: float
    pair: str
    converted: bool


@dataclass(frozen=True)
class Seam:
    date: str
    previous_date: str
    previous_pair: str
    new_pair: str
    previous_close: float
    new_open: float
    ratio: float


@dataclass(frozen=True)
class SourceSegment:
    pair: str
    converted: bool
    first_date: str
    last_date: str


@dataclass
class CoinSeries:
    code: str
    rows: list[BuiltRow] = field(default_factory=list)
    segments: list[SourceSegment] = field(default_factory=list)
    gaps: list[str] = field(default_factory=list)
    seams: list[Seam] = field(default_factory=list)


@dataclass
class BuildResult:
    snapshot_dir: Path
    manifest_sha256: str
    codes_written: list[str]
    total_rows: int
    coins_with_no_data: list[str]
    gap_counts: dict[str, int]
    seams: list[Seam]
    unchanged: bool = False


def policy_dates(policy: ScreeningPolicy = SCREENING) -> tuple[str, str, datetime]:
    """Return (start_date, end_date, cutoff_utc) from screening policy."""
    return policy.default_start_date, policy.end_date, policy.cutoff_utc


def snapshot_dirname(start_date: str, end_date: str) -> str:
    return f"{_SNAPSHOT_DIR_PREFIX}{start_date}_{end_date}"


def default_snapshot_dir(
    start_date: str,
    end_date: str,
    *,
    snapshot_root: Path = _DEFAULT_SNAPSHOT_ROOT,
) -> Path:
    return snapshot_root / snapshot_dirname(start_date, end_date)


def frame_code(cmc_symbol: str) -> str:
    return f"{cmc_symbol}-USDT"


def frame_relpath(cmc_symbol: str) -> str:
    return f"frames/{frame_code(cmc_symbol)}.csv"


def _date_in_valid_window(day: str, valid_from: str, valid_to: str) -> bool:
    """Empty bounds are open-ended."""
    if valid_from and day < valid_from:
        return False
    if valid_to and day > valid_to:
        return False
    return True


def _iter_days(start_date: str, end_date: str) -> list[str]:
    start = date_cls.fromisoformat(start_date)
    end = date_cls.fromisoformat(end_date)
    if start > end:
        raise SnapshotError(f"start_date {start_date} is after end_date {end_date}")
    out: list[str] = []
    cur = start
    while cur <= end:
        out.append(cur.isoformat())
        cur += timedelta(days=1)
    return out


def _ms_to_utc_datetime(ms: int) -> datetime:
    return datetime.fromtimestamp(ms / 1000.0, tz=timezone.utc)


def _cutoff_as_utc(cutoff: datetime) -> datetime:
    if cutoff.tzinfo is None:
        return cutoff.replace(tzinfo=timezone.utc)
    return cutoff.astimezone(timezone.utc)


def _parse_kline_zip(
    zip_path: Path,
    *,
    cutoff_utc: datetime,
    start_date: str,
    end_date: str,
) -> dict[str, RawBar]:
    """Parse a monthly kline zip into date -> RawBar.

    Cutoff is enforced only for bars whose UTC day falls inside
    ``[start_date, end_date]``.
    """
    cutoff = _cutoff_as_utc(cutoff_utc)
    bars: dict[str, RawBar] = {}
    with zipfile.ZipFile(zip_path) as zf:
        names = [n for n in zf.namelist() if n.endswith(".csv")]
        if not names:
            raise SnapshotError(f"no CSV inside {zip_path.name}")
        if len(names) > 1:
            raise SnapshotError(
                f"multiple CSV files in {zip_path.name}: {names}"
            )
        with zf.open(names[0]) as raw:
            text = io.TextIOWrapper(raw, encoding="utf-8", newline="")
            reader = csv.reader(text)
            for row in reader:
                if not row:
                    continue
                if row[0].strip().lower() in ("open_time", "open time"):
                    continue
                if len(row) < 8:
                    raise SnapshotError(
                        f"kline row in {zip_path.name} has fewer than 8 columns"
                    )
                open_unit = ba.detect_open_time_unit(row[0])
                if open_unit != "ms":
                    raise SnapshotError(
                        f"open time not in milliseconds in {zip_path.name}: "
                        f"detected {open_unit}"
                    )
                close_unit = ba.detect_open_time_unit(row[6])
                if close_unit != "ms":
                    raise SnapshotError(
                        f"close time not in milliseconds in {zip_path.name}: "
                        f"detected {close_unit}"
                    )
                try:
                    open_time_ms = int(float(row[0]))
                    close_time_ms = int(float(row[6]))
                    o = float(row[1])
                    h = float(row[2])
                    low = float(row[3])
                    c = float(row[4])
                    quote_volume = float(row[7])
                except (TypeError, ValueError) as exc:
                    raise SnapshotError(
                        f"invalid kline fields in {zip_path.name}: {exc}"
                    ) from exc
                if close_time_ms <= open_time_ms:
                    raise SnapshotError(
                        f"close_time must be > open_time in {zip_path.name}: "
                        f"{close_time_ms} <= {open_time_ms}"
                    )
                if open_time_ms % _MS_PER_DAY != 0:
                    raise SnapshotError(
                        f"open_time must be 00:00 UTC in {zip_path.name}: "
                        f"{open_time_ms}"
                    )
                day = ba.open_time_to_utc_date(open_time_ms, "ms")
                if start_date <= day <= end_date:
                    close_dt = _ms_to_utc_datetime(close_time_ms)
                    if close_dt >= cutoff:
                        raise SnapshotError(
                            f"close time {close_dt.isoformat()} is not before "
                            f"cutoff {cutoff.isoformat()} in {zip_path.name}"
                        )
                if day in bars:
                    raise SnapshotError(
                        f"duplicate UTC day {day} in {zip_path.name}"
                    )
                bars[day] = RawBar(
                    date=day,
                    open=o,
                    high=h,
                    low=low,
                    close=c,
                    quote_volume=quote_volume,
                    open_time_ms=open_time_ms,
                    close_time_ms=close_time_ms,
                )
    return bars


def _pair_quotes(base: str) -> list[str]:
    """Return USDT/BTC pair symbols for a base, skipping quote==base."""
    pairs: list[str] = []
    for quote in ("USDT", "BTC"):
        if base == quote:
            continue
        pairs.append(f"{base}{quote}")
    return pairs


def _month_span(start_date: str, end_date: str) -> tuple[str, str]:
    return start_date[:7], end_date[:7]


def load_pair_bars_offline(
    pair: str,
    *,
    cache_dir: Path,
    from_month: str,
    to_month: str,
    cutoff_utc: datetime,
    start_date: str,
    end_date: str,
) -> dict[str, RawBar]:
    """Load and verify all offline monthly zips for ``pair`` in the month range."""
    keys = ba.list_monthly_zip_keys(
        pair,
        from_month=from_month,
        to_month=to_month,
        cache_dir=cache_dir,
        offline=True,
    )
    bars: dict[str, RawBar] = {}
    for key in keys:
        zip_month = ba.month_from_zip_key(key)
        zip_path = ba.download_zip_verified(key, cache_dir, offline=True)
        for day, bar in _parse_kline_zip(
            zip_path,
            cutoff_utc=cutoff_utc,
            start_date=start_date,
            end_date=end_date,
        ).items():
            if zip_month is not None and day[:7] != zip_month:
                raise SnapshotError(
                    f"{pair}: bar date {day} does not match zip month "
                    f"{zip_month} in {zip_path.name}"
                )
            if day in bars:
                raise SnapshotError(
                    f"{pair}: duplicate UTC day {day} across monthly zips"
                )
            bars[day] = bar
    return bars


def earliest_listing_month(listing_keys: Iterable[str]) -> str | None:
    """Return the earliest YYYY-MM among monthly zip keys, or None if none."""
    months: list[str] = []
    for key in listing_keys:
        month = ba.month_from_zip_key(key)
        if month is not None:
            months.append(month)
    if not months:
        return None
    return min(months)


def first_bar_date_for_pair(
    *,
    listing_keys: Iterable[str],
    bars_in_range: dict[str, RawBar],
    from_month: str,
) -> str | None:
    """Return the pair's first daily bar date when it falls in the snapshot months.

    The first bar is the earliest date in the earliest listing month. If that
    month is before ``from_month``, the first bar is outside the snapshot range
    and this returns None (no exclusion; out-of-range zips are not read).
    """
    earliest = earliest_listing_month(listing_keys)
    if earliest is None or earliest < from_month:
        return None
    in_month = [d for d in bars_in_range if d[:7] == earliest]
    if not in_month:
        return None
    return min(in_month)


def _require_valid_date(path: Path, line_no: int, label: str, value: str) -> str:
    if not _DATE_RE.fullmatch(value):
        raise SnapshotError(
            f"{path}:{line_no}: {label} must be YYYY-MM-DD, got {value!r}"
        )
    try:
        date_cls.fromisoformat(value)
    except ValueError as exc:
        raise SnapshotError(
            f"{path}:{line_no}: {label} is not a valid date: {value!r}"
        ) from exc
    return value


def quote_asset_from_pair(pair: str) -> str:
    """Return the quote asset suffix of a Binance spot pair symbol."""
    upper = pair.strip().upper()
    for quote in _KNOWN_QUOTES:
        if upper.endswith(quote) and len(upper) > len(quote):
            return quote
    raise SnapshotError(f"cannot infer quote asset from pair {pair!r}")


def load_corporate_actions(
    path: Path,
    *,
    known_symbols: set[str],
) -> list[CorporateAction]:
    """Load and validate corporate actions. Fail-closed on any invalid row."""
    if not path.is_file():
        raise SnapshotError(f"corporate actions file not found: {path}")
    actions: list[CorporateAction] = []
    last_spin_ref_by_symbol: dict[str, str] = {}
    with path.open(encoding="utf-8", newline="") as fh:
        reader = csv.DictReader(fh)
        if reader.fieldnames is None:
            raise SnapshotError(f"corporate actions file is empty: {path}")
        if tuple(reader.fieldnames) != _CORPORATE_ACTIONS_HEADER:
            raise SnapshotError(
                f"corporate actions header must be exactly "
                f"{list(_CORPORATE_ACTIONS_HEADER)}, got {list(reader.fieldnames)}"
            )
        for line_no, row in enumerate(reader, start=2):
            cmc_symbol = (row.get("cmc_symbol") or "").strip().upper()
            kind = (row.get("kind") or "").strip()
            last_pre = (row.get("last_pre_date") or "").strip()
            reference = (row.get("reference_date") or "").strip()
            kept = (row.get("kept_pair") or "").strip().upper()
            spun = (row.get("spun_off_pair") or "").strip().upper()
            note = (row.get("note") or "").strip()
            if cmc_symbol not in known_symbols:
                raise SnapshotError(
                    f"{path}:{line_no}: unknown cmc_symbol {cmc_symbol!r}"
                )
            if kind not in ("spin_off", "record_only"):
                raise SnapshotError(
                    f"{path}:{line_no}: kind must be 'spin_off' or "
                    f"'record_only', got {kind!r}"
                )
            last_pre = _require_valid_date(path, line_no, "last_pre_date", last_pre)
            if kind == "record_only":
                if not note:
                    raise SnapshotError(
                        f"{path}:{line_no}: record_only note must be non-empty"
                    )
                if reference or kept or spun:
                    raise SnapshotError(
                        f"{path}:{line_no}: record_only rows must leave "
                        "reference_date, kept_pair, spun_off_pair empty"
                    )
                actions.append(
                    CorporateAction(
                        cmc_symbol=cmc_symbol,
                        kind=kind,
                        last_pre_date=last_pre,
                        reference_date="",
                        kept_pair="",
                        spun_off_pair="",
                        note=note,
                    )
                )
                continue

            reference = _require_valid_date(
                path, line_no, "reference_date", reference
            )
            if not (last_pre < reference):
                raise SnapshotError(
                    f"{path}:{line_no}: require last_pre_date < reference_date "
                    f"({last_pre} vs {reference})"
                )
            if not kept or not spun:
                raise SnapshotError(
                    f"{path}:{line_no}: kept_pair and spun_off_pair must be non-empty"
                )
            prev_ref = last_spin_ref_by_symbol.get(cmc_symbol)
            if prev_ref is not None and not (prev_ref < reference):
                raise SnapshotError(
                    f"{path}:{line_no}: spin_off rows for {cmc_symbol} must appear "
                    f"in ascending reference_date order "
                    f"(previous {prev_ref} vs {reference})"
                )
            last_spin_ref_by_symbol[cmc_symbol] = reference
            actions.append(
                CorporateAction(
                    cmc_symbol=cmc_symbol,
                    kind=kind,
                    last_pre_date=last_pre,
                    reference_date=reference,
                    kept_pair=kept,
                    spun_off_pair=spun,
                    note=note,
                )
            )
    return actions


def spin_off_factor(
    action: CorporateAction,
    *,
    pair_bars: dict[str, dict[str, RawBar]],
    first_bar_dates: dict[str, str | None],
) -> AppliedSpinOff:
    """Compute the forward spin-off factor from reference-date opens."""
    if action.kind != "spin_off":
        raise SnapshotError(
            f"spin_off_factor requires kind=spin_off, got {action.kind!r}"
        )
    ref = action.reference_date
    for pair in (action.kept_pair, action.spun_off_pair):
        if first_bar_dates.get(pair) == ref:
            raise SnapshotError(
                f"spin_off {action.cmc_symbol}: {pair} first bar is on "
                f"reference_date {ref}"
            )
        if pair_bars.get(pair, {}).get(ref) is None:
            raise SnapshotError(
                f"spin_off {action.cmc_symbol}: missing {pair} bar on "
                f"reference_date {ref}"
            )
    kept_quote = quote_asset_from_pair(action.kept_pair)
    spun_quote = quote_asset_from_pair(action.spun_off_pair)
    if kept_quote not in _USD_STABLE_QUOTES or spun_quote not in _USD_STABLE_QUOTES:
        raise SnapshotError(
            f"spin_off {action.cmc_symbol}: quote assets must be USD stablecoins "
            f"{sorted(_USD_STABLE_QUOTES)}, got kept={kept_quote} spun={spun_quote}"
        )
    kept_open = pair_bars[action.kept_pair][ref].open
    spun_open = pair_bars[action.spun_off_pair][ref].open
    if not (math.isfinite(kept_open) and kept_open > 0):
        raise SnapshotError(
            f"spin_off {action.cmc_symbol}: kept_open not finite/>0 on {ref}: "
            f"{kept_open!r}"
        )
    if not (math.isfinite(spun_open) and spun_open > 0):
        raise SnapshotError(
            f"spin_off {action.cmc_symbol}: spun_off_open not finite/>0 on {ref}: "
            f"{spun_open!r}"
        )
    factor = (kept_open + spun_open) / kept_open
    return AppliedSpinOff(
        action=action,
        kept_open=kept_open,
        spun_off_open=spun_open,
        factor=factor,
        spun_off_quote=spun_quote,
    )


def apply_spin_off_to_rows(
    rows: list[BuiltRow],
    *,
    reference_date: str,
    factor: float,
) -> list[BuiltRow]:
    """Multiply OHLC for rows dated >= reference_date; leave volume unchanged."""
    out: list[BuiltRow] = []
    for row in rows:
        if row.date >= reference_date:
            out.append(
                BuiltRow(
                    date=row.date,
                    open=row.open * factor,
                    high=row.high * factor,
                    low=row.low * factor,
                    close=row.close * factor,
                    volume=row.volume,
                    pair=row.pair,
                    converted=row.converted,
                )
            )
        else:
            out.append(row)
    return out


def mixed_bar_dates(action: CorporateAction) -> list[str]:
    """UTC dates strictly between last_pre_date and reference_date."""
    if action.kind != "spin_off":
        return []
    start = date_cls.fromisoformat(action.last_pre_date) + timedelta(days=1)
    end = date_cls.fromisoformat(action.reference_date)
    out: list[str] = []
    cur = start
    while cur < end:
        out.append(cur.isoformat())
        cur += timedelta(days=1)
    return out


def _recompute_series_structure(series: CoinSeries) -> None:
    """Refresh segments, gaps, and seams from ``series.rows`` in place."""
    built = series.rows
    if not built:
        series.segments = []
        series.gaps = []
        series.seams = []
        return
    seams = _compute_seams(built)
    segments: list[SourceSegment] = []
    seg_start = 0
    for i in range(1, len(built) + 1):
        end_seg = i == len(built) or (
            built[i].pair != built[seg_start].pair
            or built[i].converted != built[seg_start].converted
        )
        if end_seg:
            first = built[seg_start]
            last = built[i - 1]
            segments.append(
                SourceSegment(
                    pair=first.pair,
                    converted=first.converted,
                    first_date=first.date,
                    last_date=last.date,
                )
            )
            seg_start = i
    first_d = date_cls.fromisoformat(built[0].date)
    last_d = date_cls.fromisoformat(built[-1].date)
    present = {r.date for r in built}
    gaps: list[str] = []
    cur = first_d
    while cur <= last_d:
        iso = cur.isoformat()
        if iso not in present:
            gaps.append(iso)
        cur += timedelta(days=1)
    series.segments = segments
    series.gaps = gaps
    series.seams = seams


def remove_mixed_bars(
    series: CoinSeries,
    action: CorporateAction,
) -> list[MixedBarRemoval]:
    """Drop bars with last_pre < date < reference_date; record provenance entries.

    For the BCH 2018 action (reference_date == 2018-11-17), refusing to remove an
    already-present 2018-11-16 row preserves byte-identical output.
    """
    doomed = set(mixed_bar_dates(action))
    if not doomed:
        return []
    present = {r.date for r in series.rows}
    hit = sorted(d for d in doomed if d in present)
    if (
        action.cmc_symbol == "BCH"
        and action.last_pre_date == "2018-11-15"
        and action.reference_date == "2018-11-17"
        and hit
    ):
        raise SnapshotError(
            "BCH 2018 spin_off mixed-bar removal would drop existing row(s) "
            f"{hit}; refusing to change byte-identical behaviour "
            "(2018-11-16 must already be absent as a listing-day exclusion)"
        )
    if not hit:
        return []
    series.rows = [r for r in series.rows if r.date not in doomed]
    _recompute_series_structure(series)
    return [
        MixedBarRemoval(code=series.code, cmc_symbol=action.cmc_symbol, date=d)
        for d in hit
    ]


def _compute_seams(built: list[BuiltRow]) -> list[Seam]:
    seams: list[Seam] = []
    for prev, cur in zip(built, built[1:]):
        if prev.pair != cur.pair:
            ratio = cur.open / prev.close if prev.close != 0 else float("inf")
            seams.append(
                Seam(
                    date=cur.date,
                    previous_date=prev.date,
                    previous_pair=prev.pair,
                    new_pair=cur.pair,
                    previous_close=prev.close,
                    new_open=cur.open,
                    ratio=ratio,
                )
            )
    return seams


def _candidate_rows_for_day(
    map_rows: list[SymbolMapRow], day: str
) -> list[SymbolMapRow]:
    return [
        r
        for r in map_rows
        if r.status == "mapped"
        and r.binance_base
        and _date_in_valid_window(day, r.valid_from, r.valid_to)
    ]


def _bar_if_not_first(
    pair: str,
    day: str,
    pair_bars: dict[str, dict[str, RawBar]],
    first_bar_dates: dict[str, str | None],
    excluded: list[dict[str, str]],
) -> RawBar | None:
    """Return the bar for ``pair`` on ``day``, or None if it is the listing-day bar."""
    bar = pair_bars.get(pair, {}).get(day)
    if bar is None:
        return None
    if first_bar_dates.get(pair) == day:
        excluded.append({"pair": pair, "date": day})
        return None
    return bar


def _build_coin_series(
    cmc_symbol: str,
    map_rows: list[SymbolMapRow],
    *,
    pair_bars: dict[str, dict[str, RawBar]],
    first_bar_dates: dict[str, str | None],
    days: list[str],
    excluded_first_bars: list[dict[str, str]],
) -> CoinSeries | None:
    """Build one coin's USDT series, or None if no rows at all."""
    code = frame_code(cmc_symbol)
    built: list[BuiltRow] = []
    for day in days:
        candidates = _candidate_rows_for_day(map_rows, day)
        bases_with_data: list[tuple[str, RawBar | None, RawBar | None]] = []
        for row in candidates:
            base = row.binance_base.strip().upper()
            usdt_pair = f"{base}USDT"
            btc_pair = f"{base}BTC" if base != "BTC" else None
            usdt_bar = _bar_if_not_first(
                usdt_pair, day, pair_bars, first_bar_dates, excluded_first_bars
            )
            btc_bar = (
                _bar_if_not_first(
                    btc_pair, day, pair_bars, first_bar_dates, excluded_first_bars
                )
                if btc_pair is not None
                else None
            )
            if usdt_bar is not None or btc_bar is not None:
                bases_with_data.append((base, usdt_bar, btc_bar))
        # Deduplicate by base (multiple map rows same base same day).
        by_base: dict[str, tuple[RawBar | None, RawBar | None]] = {}
        for base, usdt_bar, btc_bar in bases_with_data:
            if base in by_base and by_base[base] != (usdt_bar, btc_bar):
                raise SnapshotError(
                    f"{cmc_symbol}: conflicting data for base {base} on {day}"
                )
            by_base[base] = (usdt_bar, btc_bar)
        if len(by_base) > 1:
            raise SnapshotError(
                f"{cmc_symbol}: multiple bases with data on {day}: "
                f"{sorted(by_base)} "
            )
        if not by_base:
            continue
        base, (usdt_bar, btc_bar) = next(iter(by_base.items()))
        if usdt_bar is not None:
            built.append(
                BuiltRow(
                    date=day,
                    open=usdt_bar.open,
                    high=usdt_bar.high,
                    low=usdt_bar.low,
                    close=usdt_bar.close,
                    volume=usdt_bar.quote_volume,
                    pair=f"{base}USDT",
                    converted=False,
                )
            )
            continue
        assert btc_bar is not None
        btcusdt = pair_bars.get("BTCUSDT", {}).get(day)
        if btcusdt is None:
            raise SnapshotError(
                f"{cmc_symbol}: missing BTCUSDT on {day} for {base}BTC conversion"
            )
        conv_open = btc_bar.open * btcusdt.open
        conv_close = btc_bar.close * btcusdt.close
        built.append(
            BuiltRow(
                date=day,
                open=conv_open,
                high=max(conv_open, conv_close),
                low=min(conv_open, conv_close),
                close=conv_close,
                volume=btc_bar.quote_volume * btcusdt.close,
                pair=f"{base}BTC",
                converted=True,
            )
        )

    if not built:
        return None

    seams = _compute_seams(built)

    segments: list[SourceSegment] = []
    seg_start = 0
    for i in range(1, len(built) + 1):
        end_seg = i == len(built) or (
            built[i].pair != built[seg_start].pair
            or built[i].converted != built[seg_start].converted
        )
        if end_seg:
            first = built[seg_start]
            last = built[i - 1]
            segments.append(
                SourceSegment(
                    pair=first.pair,
                    converted=first.converted,
                    first_date=first.date,
                    last_date=last.date,
                )
            )
            seg_start = i

    first_d = date_cls.fromisoformat(built[0].date)
    last_d = date_cls.fromisoformat(built[-1].date)
    present = {r.date for r in built}
    gaps: list[str] = []
    cur = first_d
    while cur <= last_d:
        iso = cur.isoformat()
        if iso not in present:
            gaps.append(iso)
        cur += timedelta(days=1)

    return CoinSeries(
        code=code, rows=built, segments=segments, gaps=gaps, seams=seams
    )


def _format_csv_row(values: Iterable[object]) -> str:
    return ",".join(str(v) if not isinstance(v, float) else repr(v) for v in values)


def write_frame_csv(path: Path, rows: list[BuiltRow]) -> bytes:
    lines = ["date,open,high,low,close,volume"]
    for r in rows:
        lines.append(
            _format_csv_row([r.date, r.open, r.high, r.low, r.close, r.volume])
        )
    payload = ("\n".join(lines) + "\n").encode("utf-8")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(payload)
    return payload


def write_benchmark_csv(path: Path, bars: dict[str, RawBar], days: list[str]) -> bytes:
    lines = ["date,open,close"]
    for day in days:
        bar = bars.get(day)
        if bar is None:
            continue
        lines.append(_format_csv_row([day, bar.open, bar.close]))
    payload = ("\n".join(lines) + "\n").encode("utf-8")
    path.write_bytes(payload)
    return payload


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _sha256_file(path: Path) -> str:
    return _sha256_bytes(path.read_bytes())


def _dir_file_map(root: Path) -> dict[str, bytes]:
    mapping: dict[str, bytes] = {}
    for path in sorted(root.rglob("*")):
        if path.is_file():
            rel = path.relative_to(root).as_posix()
            mapping[rel] = path.read_bytes()
    return mapping


def _dirs_byte_identical(a: Path, b: Path) -> bool:
    return _dir_file_map(a) == _dir_file_map(b)


def _atomic_replace_dir(temp_dir: Path, target: Path) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    os.replace(temp_dir, target)


def _file_roots_covering(snapshot_dir: Path):
    from src.tools.path_utils import FileRoots

    parent = snapshot_dir.resolve().parent
    return FileRoots(
        reads="",
        writes="",
        runs=str(parent),
        runtime_root=parent,
        swarm_runs_root=parent,
        home=Path.home(),
        cwd=Path.cwd(),
    )


def _validate_snapshot(
    snapshot_dir: Path,
    *,
    codes: list[str],
    start_date: str,
    end_date: str,
    benchmark_ticker: str,
    policy: ScreeningPolicy,
) -> None:
    from backtest.frozen import load_frozen_benchmark, load_frozen_frames

    manifest_path = snapshot_dir / "manifest.json"
    roots = _file_roots_covering(snapshot_dir)
    config = {
        "codes": list(codes),
        "start_date": start_date,
        "end_date": end_date,
        "interval": policy.interval,
        "benchmark": benchmark_ticker,
    }
    load_frozen_frames(str(manifest_path), config, roots=roots)
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    ref = load_frozen_benchmark(str(manifest_path), manifest, config)
    if ref is None:
        raise SnapshotError("frozen benchmark loader returned None")
    if ref.ticker != benchmark_ticker:
        raise SnapshotError(
            f"benchmark ticker mismatch: {ref.ticker!r} != {benchmark_ticker!r}"
        )


def _seam_to_dict(s: Seam) -> dict:
    return {
        "date": s.date,
        "previous_date": s.previous_date,
        "previous_pair": s.previous_pair,
        "new_pair": s.new_pair,
        "previous_close": s.previous_close,
        "new_open": s.new_open,
        "ratio": s.ratio,
    }


def build_snapshot(
    *,
    cache_dir: Path,
    output_dir: Path | None = None,
    policy: ScreeningPolicy = SCREENING,
    universe_path: Path = _DEFAULT_UNIVERSE,
    symbol_map_path: Path = _DEFAULT_SYMBOL_MAP,
    corporate_actions_path: Path | None = None,
    snapshot_root: Path = _DEFAULT_SNAPSHOT_ROOT,
) -> BuildResult:
    """Build a deterministic screening-zone Binance snapshot from the offline cache."""
    actions_path = corporate_actions_path or _DEFAULT_CORPORATE_ACTIONS
    start_date, end_date, cutoff_utc = policy_dates(policy)
    target = output_dir or default_snapshot_dir(
        start_date, end_date, snapshot_root=snapshot_root
    )
    from_month, to_month = _month_span(start_date, end_date)
    days = _iter_days(start_date, end_date)
    benchmark_ticker = policy.benchmark

    universe = load_universe(universe_path)
    known_symbols = {sym for sym, _name, _rank in universe}
    symbol_map = load_symbol_map(symbol_map_path, universe_path=universe_path)
    by_symbol: dict[str, list[SymbolMapRow]] = {}
    for row in symbol_map:
        by_symbol.setdefault(row.cmc_symbol, []).append(row)

    corporate_actions = load_corporate_actions(
        actions_path, known_symbols=known_symbols
    )
    spin_offs = [a for a in corporate_actions if a.kind == "spin_off"]
    record_only_actions = [a for a in corporate_actions if a.kind == "record_only"]

    needed_pairs: set[str] = {"BTCUSDT"}
    for _sym, rows in by_symbol.items():
        for row in rows:
            if row.status != "mapped" or not row.binance_base:
                continue
            needed_pairs.update(_pair_quotes(row.binance_base.strip().upper()))
    for action in spin_offs:
        needed_pairs.add(action.kept_pair)
        needed_pairs.add(action.spun_off_pair)

    pair_bars: dict[str, dict[str, RawBar]] = {}
    first_bar_dates: dict[str, str | None] = {}
    source_pairs = sorted(needed_pairs)
    for pair in source_pairs:
        listing = ba.load_pair_listing(cache_dir, pair)
        pair_bars[pair] = load_pair_bars_offline(
            pair,
            cache_dir=cache_dir,
            from_month=from_month,
            to_month=to_month,
            cutoff_utc=cutoff_utc,
            start_date=start_date,
            end_date=end_date,
        )
        first_bar_dates[pair] = first_bar_date_for_pair(
            listing_keys=listing.keys,
            bars_in_range=pair_bars[pair],
            from_month=from_month,
        )

    if first_bar_dates.get("BTCUSDT") is not None:
        raise SnapshotError(
            f"BTCUSDT first (listing-day) bar "
            f"{first_bar_dates['BTCUSDT']} falls inside the policy range; "
            "benchmark and BTC conversion must not use a listing-day bar"
        )

    # Restrict bars to the screening day window (months may include edges).
    for pair, bars in pair_bars.items():
        pair_bars[pair] = {
            d: b for d, b in bars.items() if start_date <= d <= end_date
        }

    series_by_code: dict[str, CoinSeries] = {}
    coins_with_no_data: list[str] = []
    excluded_first_bars: list[dict[str, str]] = []

    for cmc_symbol, _name, _rank in universe:
        mapped = [r for r in by_symbol.get(cmc_symbol, []) if r.status == "mapped"]
        if not mapped:
            coins_with_no_data.append(cmc_symbol)
            continue
        series = _build_coin_series(
            cmc_symbol,
            mapped,
            pair_bars=pair_bars,
            first_bar_dates=first_bar_dates,
            days=days,
            excluded_first_bars=excluded_first_bars,
        )
        if series is None:
            coins_with_no_data.append(cmc_symbol)
            continue
        series_by_code[series.code] = series

    coins_with_no_data = sorted(coins_with_no_data)
    # Deduplicate exclusions (same pair/day can be seen once per coin path) and sort.
    excluded_unique = {
        (item["date"], item["pair"]): item for item in excluded_first_bars
    }
    excluded_first_bars = [
        excluded_unique[key] for key in sorted(excluded_unique)
    ]

    # Mixed-bar removals, then forward spin-off adjustments (seams on adjusted rows).
    applied_actions: list[AppliedSpinOff] = []
    mixed_bar_removals: list[MixedBarRemoval] = []
    for action in spin_offs:
        code = frame_code(action.cmc_symbol)
        series = series_by_code.get(code)
        if series is not None:
            mixed_bar_removals.extend(remove_mixed_bars(series, action))
        applied = spin_off_factor(
            action,
            pair_bars=pair_bars,
            first_bar_dates=first_bar_dates,
        )
        if series is not None:
            ref_rows = [r for r in series.rows if r.date == action.reference_date]
            if len(ref_rows) != 1 or ref_rows[0].pair != action.kept_pair:
                got = ref_rows[0].pair if len(ref_rows) == 1 else None
                raise SnapshotError(
                    f"spin_off {action.cmc_symbol}: series on "
                    f"reference_date {action.reference_date} must use "
                    f"kept_pair {action.kept_pair}, got {got!r}"
                )
            series.rows = apply_spin_off_to_rows(
                series.rows,
                reference_date=action.reference_date,
                factor=applied.factor,
            )
            _recompute_series_structure(series)
        applied_actions.append(applied)

    all_seams: list[Seam] = []
    for code in sorted(series_by_code):
        all_seams.extend(series_by_code[code].seams)

    temp_dir = target.parent / f".{target.name}.{os.getpid()}.tmp"
    if temp_dir.exists():
        shutil.rmtree(temp_dir)
    temp_dir.mkdir(parents=True, exist_ok=False)
    try:
        frames_meta: dict[str, dict] = {}
        total_rows = 0
        for code in sorted(series_by_code):
            series = series_by_code[code]
            cmc = code.removesuffix("-USDT")
            rel = frame_relpath(cmc)
            abs_path = temp_dir / rel
            raw = write_frame_csv(abs_path, series.rows)
            frames_meta[code] = {
                "path": rel,
                "sha256": _sha256_bytes(raw),
                "rows": len(series.rows),
            }
            total_rows += len(series.rows)

        bench_raw = write_benchmark_csv(
            temp_dir / "benchmark_prices.csv",
            pair_bars.get("BTCUSDT", {}),
            days,
        )
        benchmark_input = {
            "path": "benchmark_prices.csv",
            "ticker": benchmark_ticker,
            "sha256": _sha256_bytes(bench_raw),
        }

        terminal_last_dates = {
            code: series.rows[-1].date
            for code, series in sorted(series_by_code.items())
            if series.rows and series.rows[-1].date < end_date
        }
        provenance = {
            "builder": BUILDER_NAME,
            "policy_dates": {
                "default_start_date": start_date,
                "end_date": end_date,
                "cutoff_utc": _cutoff_as_utc(cutoff_utc).strftime(
                    "%Y-%m-%dT%H:%M:%SZ"
                ),
            },
            "source_pairs": source_pairs,
            "source_segments": {
                code: [
                    {
                        "pair": seg.pair,
                        "converted": seg.converted,
                        "first_date": seg.first_date,
                        "last_date": seg.last_date,
                    }
                    for seg in series.segments
                ]
                for code, series in sorted(series_by_code.items())
            },
            "gaps": {
                code: series.gaps for code, series in sorted(series_by_code.items())
            },
            "seams": [_seam_to_dict(s) for s in all_seams],
            "converted_high_low": _CONVERTED_HIGH_LOW_NOTE,
            "excluded_first_bars": excluded_first_bars,
            "corporate_action_mixed_bars": [
                {
                    "code": m.code,
                    "cmc_symbol": m.cmc_symbol,
                    "date": m.date,
                    "reason": m.reason,
                }
                for m in mixed_bar_removals
            ],
            "corporate_actions": [
                *[
                    {
                        "cmc_symbol": a.action.cmc_symbol,
                        "kind": a.action.kind,
                        "last_pre_date": a.action.last_pre_date,
                        "reference_date": a.action.reference_date,
                        "kept_pair": a.action.kept_pair,
                        "spun_off_pair": a.action.spun_off_pair,
                        "spun_off_quote": a.spun_off_quote,
                        "note": a.action.note,
                        "kept_open": a.kept_open,
                        "spun_off_open": a.spun_off_open,
                        "factor": repr(a.factor),
                    }
                    for a in applied_actions
                ],
                *[
                    {
                        "cmc_symbol": a.cmc_symbol,
                        "kind": a.kind,
                        "last_pre_date": a.last_pre_date,
                        "reference_date": a.reference_date,
                        "kept_pair": a.kept_pair,
                        "spun_off_pair": a.spun_off_pair,
                        "note": a.note,
                    }
                    for a in record_only_actions
                ],
            ],
            "terminal_last_dates": terminal_last_dates,
            "coins_with_no_data": coins_with_no_data,
        }

        manifest = {
            "schema_version": 1,
            "interval": policy.interval,
            "frames": frames_meta,
            "benchmark_input": benchmark_input,
            "provenance": provenance,
        }
        manifest_text = json.dumps(manifest, indent=2, sort_keys=True) + "\n"
        (temp_dir / "manifest.json").write_text(manifest_text, encoding="utf-8")

        codes_written = sorted(frames_meta)
        if codes_written:
            _validate_snapshot(
                temp_dir,
                codes=codes_written,
                start_date=start_date,
                end_date=end_date,
                benchmark_ticker=benchmark_ticker,
                policy=policy,
            )

        manifest_sha = _sha256_file(temp_dir / "manifest.json")
        gap_counts = {code: len(series_by_code[code].gaps) for code in codes_written}

        if target.exists():
            if _dirs_byte_identical(temp_dir, target):
                shutil.rmtree(temp_dir)
                return BuildResult(
                    snapshot_dir=target,
                    manifest_sha256=_sha256_file(target / "manifest.json"),
                    codes_written=codes_written,
                    total_rows=total_rows,
                    coins_with_no_data=coins_with_no_data,
                    gap_counts=gap_counts,
                    seams=all_seams,
                    unchanged=True,
                )
            shutil.rmtree(temp_dir)
            raise SnapshotError(
                f"snapshot target already exists with different bytes: {target}"
            )

        _atomic_replace_dir(temp_dir, target)
        return BuildResult(
            snapshot_dir=target,
            manifest_sha256=manifest_sha,
            codes_written=codes_written,
            total_rows=total_rows,
            coins_with_no_data=coins_with_no_data,
            gap_counts=gap_counts,
            seams=all_seams,
            unchanged=False,
        )
    except Exception:
        if temp_dir.exists():
            shutil.rmtree(temp_dir, ignore_errors=True)
        raise


def _top_seams(seams: list[Seam], n: int = 10) -> list[Seam]:
    return sorted(seams, key=lambda s: abs(s.ratio - 1.0), reverse=True)[:n]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m lab.research.binance_snapshot",
        description="Build a deterministic Binance screening-zone frozen snapshot.",
    )
    sub = parser.add_subparsers(dest="command", required=True)
    build = sub.add_parser("build", help="Build snapshot from the offline archive cache.")
    build.add_argument(
        "--cache-dir",
        type=Path,
        default=ba.default_cache_dir(),
        help="Binance archive cache directory",
    )
    build.add_argument(
        "--output-dir",
        type=Path,
        default=None,
        help="Snapshot directory (default: ~/.vibe-trading/runs/_snapshots/...)",
    )
    build.add_argument("--universe", type=Path, default=_DEFAULT_UNIVERSE)
    build.add_argument("--symbol-map", type=Path, default=_DEFAULT_SYMBOL_MAP)
    build.add_argument(
        "--corporate-actions",
        type=Path,
        default=_DEFAULT_CORPORATE_ACTIONS,
        help="Corporate actions CSV (spin_off / record_only)",
    )
    args = parser.parse_args(argv)
    if args.command != "build":
        parser.error(f"unknown command {args.command!r}")
        return 2

    try:
        result = build_snapshot(
            cache_dir=args.cache_dir,
            output_dir=args.output_dir,
            universe_path=args.universe,
            symbol_map_path=args.symbol_map,
            corporate_actions_path=args.corporate_actions,
        )
    except (SnapshotError, ba.ArchiveError, ValueError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    if result.unchanged:
        print("unchanged")
    print(f"snapshot path: {result.snapshot_dir}")
    print(f"manifest sha256: {result.manifest_sha256}")
    print(f"python_version: {sys.version.split()[0]}")
    print(f"pandas_version: {pd.__version__}")
    print(f"codes written: {len(result.codes_written)}")
    print(f"total rows: {result.total_rows}")
    print(
        "coins with no data: "
        + (
            ", ".join(result.coins_with_no_data)
            if result.coins_with_no_data
            else "(none)"
        )
    )
    try:
        built_manifest = json.loads(
            (result.snapshot_dir / "manifest.json").read_text(encoding="utf-8")
        )
        source_pairs = (built_manifest.get("provenance") or {}).get("source_pairs") or []
        cache = args.cache_dir
        listing_lines: list[str] = []
        for pair in source_pairs:
            try:
                listing = ba.load_pair_listing(cache, pair)
                listing_lines.append(f"  {pair}: {listing.fetched_at_utc}")
            except ba.ArchiveError:
                listing_lines.append(f"  {pair}: (missing listing)")
        print("listing_fetched_at_utc:")
        print("\n".join(listing_lines) if listing_lines else "  (none)")
    except (OSError, UnicodeError, json.JSONDecodeError, TypeError):
        print("listing_fetched_at_utc: (unavailable)")
    for code, count in sorted(result.gap_counts.items()):
        print(f"gaps {code}: {count}")
    top = _top_seams(result.seams, 10)
    print(f"top seams by |ratio - 1| ({len(top)}):")
    for s in top:
        print(
            f"  {s.date} {s.previous_pair}->{s.new_pair} "
            f"ratio={repr(s.ratio)} |r-1|={repr(abs(s.ratio - 1.0))}"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
