"""Offline snapshot audit, OKX close cross-check, and Binance 1h halt report.

``audit`` is read-only and never touches the network.
``cross-check`` maps codes via ``okx_instids.csv`` and may call OKX public
``history-candles`` (throttled to the documented IP rate limit).
``halts`` downloads BTCUSDT/ETHUSDT 1h monthly klines (network allowed) and
reports UTC days with fewer than 24 hourly bars. A missing hourly bar means no
trade in that hour on Binance (halt or archive gap); only 2018-02-08 is
confirmed by news; on such days daily bars cover part of the day.
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import io
import json
import math
import re
import sys
import time
import zipfile
from collections import defaultdict
from dataclasses import dataclass
from datetime import date as date_cls
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from lab.research import binance_archive as ba
from lab.research.binance_coverage import (
    _DEFAULT_SYMBOL_MAP,
    _DEFAULT_UNIVERSE,
    load_symbol_map,
)
from lab.research.binance_snapshot import (
    default_snapshot_dir,
    frame_code,
    policy_dates,
)
from lab.screening.policy import SCREENING, ScreeningPolicy

_PROVENANCE_LIST_KEYS = (
    "seams",
    "corporate_actions",
    "corporate_action_mixed_bars",
    "excluded_first_bars",
)
_PROVENANCE_DICT_KEYS = (
    "gaps",
    "source_segments",
)
_SEAM_REQUIRED_FIELDS = (
    "date",
    "previous_date",
    "previous_pair",
    "new_pair",
    "previous_close",
    "new_open",
    "ratio",
)
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

# OKX V5 public market data (documented):
# https://www.okx.com/docs-v5/en/#order-book-trading-market-data-get-candlesticks
# https://www.okx.com/docs-v5/en/#order-book-trading-market-data-get-candlesticks-history
_OKX_CANDLES_URL = "https://www.okx.com/api/v5/market/candles"
_OKX_HISTORY_CANDLES_URL = "https://www.okx.com/api/v5/market/history-candles"
_OKX_BAR = "1Dutc"
_OKX_LIMIT = 300
_OKX_MAX_RETRIES = 4
_OKX_BACKOFF = (0.5, 1.0, 2.0, 4.0)
# GET /api/v5/market/history-candles — Rate Limit: 20 requests per 2 seconds (IP).
# https://www.okx.com/docs-v5/en/#order-book-trading-market-data-get-candlesticks-history
_OKX_HISTORY_RATE_LIMIT = 20
_OKX_HISTORY_RATE_WINDOW_S = 2.0
_OKX_HISTORY_DOCS = (
    "https://www.okx.com/docs-v5/en/#order-book-trading-market-data-get-candlesticks-history"
)
_DIFF_FLAG = 0.03
_SEAM_RATIO_FLAG = 0.03

_DEFAULT_OKX_INSTIDS = Path(__file__).resolve().parent / "okx_instids.csv"

_HALT_PAIRS = ("BTCUSDT", "ETHUSDT")
_HALT_INTERVAL = "1h"
_HALT_FULL_HOURS = 24
_HALT_LONG_THRESHOLD = 19

FetchJson = Callable[[str], dict]
FetchBytes = ba.FetchBytes


class AuditError(Exception):
    """Hard audit / cross-check failure."""


@dataclass
class FrameRow:
    date: str
    open: float
    high: float
    low: float
    close: float
    volume: float


@dataclass
class LoadedFrame:
    code: str
    path: Path
    rows: list[FrameRow]
    raw: bytes


@dataclass
class Violation:
    where: str
    message: str


@dataclass
class ReturnHit:
    abs_return: float
    ret: float
    date: str
    code: str
    prev_date: str
    prev_pair: str
    pair: str
    across_gap: bool


@dataclass
class CrossCheckRow:
    code: str
    okx_inst_id: str
    okx_first: str
    okx_last: str
    overlap_days: int
    median_diff: float | None
    max_diff: float | None
    flagged_days: list[str]
    note: str = ""


def resolve_default_snapshot_dir(policy: ScreeningPolicy = SCREENING) -> Path:
    start, end, _cutoff = policy_dates(policy)
    return default_snapshot_dir(start, end)


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _finite_positive(value: float) -> bool:
    return math.isfinite(value) and value > 0


def _finite_nonnegative(value: float) -> bool:
    return math.isfinite(value) and value >= 0


def load_manifest(snapshot_dir: Path) -> dict:
    path = snapshot_dir / "manifest.json"
    if not path.is_file():
        raise AuditError(f"missing manifest.json in {snapshot_dir}")
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise AuditError(f"invalid manifest.json: {exc}") from exc


def _parse_frame_csv(raw: bytes, *, code: str) -> list[FrameRow]:
    text = raw.decode("utf-8")
    reader = csv.DictReader(text.splitlines())
    required = {"date", "open", "high", "low", "close", "volume"}
    if reader.fieldnames is None or required - set(reader.fieldnames):
        raise AuditError(f"{code}: frame CSV missing required columns")
    rows: list[FrameRow] = []
    for i, row in enumerate(reader, start=2):
        try:
            rows.append(
                FrameRow(
                    date=(row["date"] or "").strip(),
                    open=float(row["open"]),
                    high=float(row["high"]),
                    low=float(row["low"]),
                    close=float(row["close"]),
                    volume=float(row["volume"]),
                )
            )
        except (TypeError, ValueError, KeyError) as exc:
            raise AuditError(f"{code}: invalid row at line {i}: {exc}") from exc
    return rows


def load_frames(snapshot_dir: Path, manifest: dict) -> dict[str, LoadedFrame]:
    frames_meta = manifest.get("frames")
    if not isinstance(frames_meta, dict):
        raise AuditError("manifest.frames must be an object")
    out: dict[str, LoadedFrame] = {}
    for code, entry in frames_meta.items():
        if not isinstance(entry, dict) or not isinstance(entry.get("path"), str):
            raise AuditError(f"{code}: invalid frame entry")
        path = snapshot_dir / entry["path"]
        if not path.is_file():
            raise AuditError(f"{code}: missing frame file {entry['path']}")
        raw = path.read_bytes()
        rows = _parse_frame_csv(raw, code=code)
        out[code] = LoadedFrame(code=code, path=path, rows=rows, raw=raw)
    return out


def _require_calendar_date(value: str, *, where: str) -> list[Violation]:
    if not value or not _DATE_RE.fullmatch(value):
        return [Violation(where, f"invalid date string: {value!r}")]
    try:
        date_cls.fromisoformat(value)
    except ValueError:
        return [Violation(where, f"invalid calendar date: {value!r}")]
    return []


def _require_finite_number(value: object, *, where: str, label: str) -> list[Violation]:
    try:
        number = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return [Violation(where, f"{label} not numeric: {value!r}")]
    if not math.isfinite(number):
        return [Violation(where, f"{label} not finite: {value!r}")]
    return []


def _validate_provenance_structure(provenance: object) -> list[Violation]:
    violations: list[Violation] = []
    if not isinstance(provenance, dict):
        return [Violation("provenance", "must be an object")]
    for key in _PROVENANCE_LIST_KEYS:
        if key not in provenance:
            violations.append(Violation("provenance", f"missing {key}"))
            continue
        if not isinstance(provenance[key], list):
            violations.append(Violation("provenance", f"{key} must be a list"))
    for key in _PROVENANCE_DICT_KEYS:
        if key not in provenance:
            violations.append(Violation("provenance", f"missing {key}"))
            continue
        if not isinstance(provenance[key], dict):
            violations.append(Violation("provenance", f"{key} must be an object"))
    if violations:
        return violations

    for i, seam in enumerate(provenance["seams"]):
        where = f"provenance.seams[{i}]"
        if not isinstance(seam, dict):
            violations.append(Violation(where, "must be an object"))
            continue
        for field in _SEAM_REQUIRED_FIELDS:
            if field not in seam:
                violations.append(Violation(where, f"missing {field}"))
        violations.extend(_require_calendar_date(str(seam.get("date") or ""), where=where))
        violations.extend(
            _require_calendar_date(str(seam.get("previous_date") or ""), where=where)
        )
        for label in ("previous_close", "new_open", "ratio"):
            violations.extend(
                _require_finite_number(seam.get(label), where=where, label=label)
            )

    for i, action in enumerate(provenance["corporate_actions"]):
        where = f"provenance.corporate_actions[{i}]"
        if not isinstance(action, dict):
            violations.append(Violation(where, "must be an object"))
            continue
        if not (action.get("cmc_symbol") or "").strip():
            violations.append(Violation(where, "missing cmc_symbol"))
        kind = action.get("kind")
        if kind not in ("spin_off", "record_only"):
            violations.append(Violation(where, f"invalid kind: {kind!r}"))
        violations.extend(
            _require_calendar_date(str(action.get("last_pre_date") or ""), where=where)
        )
        if kind == "spin_off":
            violations.extend(
                _require_calendar_date(
                    str(action.get("reference_date") or ""), where=where
                )
            )
            violations.extend(
                _require_finite_number(action.get("factor"), where=where, label="factor")
            )
            for label in ("kept_open", "spun_off_open"):
                violations.extend(
                    _require_finite_number(action.get(label), where=where, label=label)
                )

    for i, item in enumerate(provenance["corporate_action_mixed_bars"]):
        where = f"provenance.corporate_action_mixed_bars[{i}]"
        if not isinstance(item, dict):
            violations.append(Violation(where, "must be an object"))
            continue
        violations.extend(
            _require_calendar_date(str(item.get("date") or ""), where=where)
        )

    for i, item in enumerate(provenance["excluded_first_bars"]):
        where = f"provenance.excluded_first_bars[{i}]"
        if not isinstance(item, dict):
            violations.append(Violation(where, "must be an object"))
            continue
        violations.extend(
            _require_calendar_date(str(item.get("date") or ""), where=where)
        )
        if not (item.get("pair") or "").strip():
            violations.append(Violation(where, "missing pair"))

    gaps = provenance["gaps"]
    for code, days in gaps.items():
        where = f"provenance.gaps[{code}]"
        if not isinstance(days, list):
            violations.append(Violation(where, "must be a list"))
            continue
        for day in days:
            violations.extend(_require_calendar_date(str(day), where=where))

    segments = provenance["source_segments"]
    for code, segs in segments.items():
        where = f"provenance.source_segments[{code}]"
        if not isinstance(segs, list):
            violations.append(Violation(where, "must be a list"))
            continue
        for i, seg in enumerate(segs):
            sw = f"{where}[{i}]"
            if not isinstance(seg, dict):
                violations.append(Violation(sw, "must be an object"))
                continue
            if not (seg.get("pair") or "").strip():
                violations.append(Violation(sw, "missing pair"))
            for label in ("first_date", "last_date"):
                violations.extend(
                    _require_calendar_date(str(seg.get(label) or ""), where=sw)
                )
            if "converted" in seg and not isinstance(seg.get("converted"), bool):
                violations.append(Violation(sw, "converted must be a bool"))
    return violations


def _pair_for_day(segments: list[dict], day: str) -> str | None:
    for seg in segments:
        first = str(seg.get("first_date") or "")
        last = str(seg.get("last_date") or "")
        if first <= day <= last:
            return str(seg.get("pair") or "") or None
    return None


def _adjacent_pairs(
    segments: list[dict], day: str
) -> tuple[str | None, str | None]:
    prev_pair: str | None = None
    next_pair: str | None = None
    for seg in sorted(segments, key=lambda s: str(s.get("first_date") or "")):
        last = str(seg.get("last_date") or "")
        first = str(seg.get("first_date") or "")
        pair = str(seg.get("pair") or "") or None
        if last < day:
            prev_pair = pair
        if first > day and next_pair is None:
            next_pair = pair
    return prev_pair, next_pair


def _spin_offs_for_code(actions: list[dict], code: str) -> list[dict]:
    """Return spin_offs for ``code`` sorted by ascending reference_date."""
    cmc = code.removesuffix("-USDT")
    out: list[dict] = []
    for action in actions:
        if not isinstance(action, dict):
            continue
        if (action.get("cmc_symbol") or "").upper() != cmc.upper():
            continue
        if action.get("kind") != "spin_off":
            continue
        out.append(action)
    return sorted(out, key=lambda a: str(a.get("reference_date") or ""))


def _apply_spin_off_factors(
    value: float,
    actions: list[dict],
    day: str,
) -> float:
    """Multiply ``value`` by each applicable factor one at a time (builder order).

    Factors are applied in ascending ``reference_date`` order, matching
    ``apply_spin_off_to_rows`` called once per CSV spin_off row:
    ``close = (raw * f1) * f2``.
    """
    out = value
    for action in actions:
        ref = str(action.get("reference_date") or "")
        if ref and day >= ref:
            out = out * float(action["factor"])
    return out


def _strip_spin_off_factors(
    value: float,
    actions: list[dict],
    day: str,
) -> float:
    """Undo ``_apply_spin_off_factors`` by dividing one at a time in reverse order."""
    out = value
    for action in reversed(actions):
        ref = str(action.get("reference_date") or "")
        if ref and day >= ref:
            out = out / float(action["factor"])
    return out


def _audit_parse_zip_ohlc(zip_path: Path) -> dict[str, tuple[float, float]]:
    """Return date -> (open, close) using archive time helpers only."""
    out: dict[str, tuple[float, float]] = {}
    with zipfile.ZipFile(zip_path) as zf:
        names = [n for n in zf.namelist() if n.endswith(".csv")]
        if not names:
            raise AuditError(f"no CSV inside {zip_path.name}")
        with zf.open(names[0]) as raw:
            text = io.TextIOWrapper(raw, encoding="utf-8", newline="")
            reader = csv.reader(text)
            for row in reader:
                if not row or row[0].strip().lower() in ("open_time", "open time"):
                    continue
                if len(row) < 5:
                    continue
                unit = ba.detect_open_time_unit(row[0])
                day = ba.open_time_to_utc_date(row[0], unit)
                out[day] = (float(row[1]), float(row[4]))
    return out


def _audit_load_pair_ohlc(
    pair: str,
    *,
    cache_dir: Path,
    start_date: str,
    end_date: str,
) -> dict[str, tuple[float, float]]:
    from_month, to_month = start_date[:7], end_date[:7]
    try:
        keys = ba.list_monthly_zip_keys(
            pair,
            from_month=from_month,
            to_month=to_month,
            cache_dir=cache_dir,
            offline=True,
        )
    except ba.ArchiveError as exc:
        raise AuditError(f"cache load failed for {pair}: {exc}") from exc
    bars: dict[str, tuple[float, float]] = {}
    for key in keys:
        zip_path = ba.download_zip_verified(key, cache_dir, offline=True)
        for day, ohlc in _audit_parse_zip_ohlc(zip_path).items():
            if start_date <= day <= end_date:
                bars[day] = ohlc
    return bars


def hard_check_snapshot(
    snapshot_dir: Path,
    *,
    policy: ScreeningPolicy = SCREENING,
    cache_dir: Path | None = None,
    symbol_map_path: Path = _DEFAULT_SYMBOL_MAP,
    universe_path: Path = _DEFAULT_UNIVERSE,
) -> list[Violation]:
    """Return every hard-check violation (empty means pass)."""
    start_date, end_date, cutoff_utc = policy_dates(policy)
    cache = cache_dir if cache_dir is not None else ba.default_cache_dir()
    violations: list[Violation] = []
    try:
        manifest = load_manifest(snapshot_dir)
    except AuditError as exc:
        return [Violation("manifest", str(exc))]

    provenance = manifest.get("provenance")
    violations.extend(_validate_provenance_structure(provenance))
    if not isinstance(provenance, dict):
        provenance = {}

    frames_meta = manifest.get("frames")
    if not isinstance(frames_meta, dict):
        violations.append(Violation("manifest", "frames must be an object"))
        frames_meta = {}

    try:
        frames = load_frames(snapshot_dir, manifest) if frames_meta else {}
    except AuditError as exc:
        violations.append(Violation("frames", str(exc)))
        frames = {}

    # Expected mapped-coin frame set.
    try:
        map_rows = load_symbol_map(symbol_map_path, universe_path=universe_path)
        expected_codes = sorted(
            {
                frame_code(row.cmc_symbol)
                for row in map_rows
                if row.status == "mapped" and row.binance_base
            }
        )
        actual_codes = sorted(frames_meta)
        if actual_codes != expected_codes:
            violations.append(
                Violation(
                    "frames",
                    f"frame code set {actual_codes!r} != mapped coins "
                    f"{expected_codes!r}",
                )
            )
    except (OSError, ValueError, TypeError) as exc:
        violations.append(Violation("symbol_map", f"failed to load: {exc}"))

    segments_by_code = provenance.get("source_segments") or {}
    actions = provenance.get("corporate_actions") or []
    mixed_bars = provenance.get("corporate_action_mixed_bars") or []
    excluded = provenance.get("excluded_first_bars") or []
    if not isinstance(segments_by_code, dict):
        segments_by_code = {}
    if not isinstance(actions, list):
        actions = []
    if not isinstance(mixed_bars, list):
        mixed_bars = []
    if not isinstance(excluded, list):
        excluded = []

    excluded_keys = {
        (str(item.get("pair") or ""), str(item.get("date") or ""))
        for item in excluded
        if isinstance(item, dict)
    }
    mixed_keys = {
        (str(item.get("code") or ""), str(item.get("date") or ""))
        for item in mixed_bars
        if isinstance(item, dict)
    }

    # Cache ohlc for pairs we need (source_pairs or segment pairs + BTCUSDT).
    needed_pairs: set[str] = {"BTCUSDT"}
    source_pairs = provenance.get("source_pairs")
    if isinstance(source_pairs, list):
        needed_pairs.update(str(p) for p in source_pairs if p)
    for segs in segments_by_code.values():
        if not isinstance(segs, list):
            continue
        for seg in segs:
            if isinstance(seg, dict) and seg.get("pair"):
                needed_pairs.add(str(seg["pair"]))
    for action in actions:
        if isinstance(action, dict) and action.get("kind") == "spin_off":
            if action.get("kept_pair"):
                needed_pairs.add(str(action["kept_pair"]))
            if action.get("spun_off_pair"):
                needed_pairs.add(str(action["spun_off_pair"]))

    pair_ohlc: dict[str, dict[str, tuple[float, float]]] = {}
    cache_error: str | None = None
    try:
        for pair in sorted(needed_pairs):
            pair_ohlc[pair] = _audit_load_pair_ohlc(
                pair,
                cache_dir=cache,
                start_date=start_date,
                end_date=end_date,
            )
    except AuditError as exc:
        cache_error = str(exc)
        violations.append(Violation("cache", cache_error))

    # Recompute spin-off factors from cache.
    if cache_error is None:
        for i, action in enumerate(actions):
            if not isinstance(action, dict) or action.get("kind") != "spin_off":
                continue
            where = f"provenance.corporate_actions[{i}]"
            kept = str(action.get("kept_pair") or "")
            spun = str(action.get("spun_off_pair") or "")
            ref = str(action.get("reference_date") or "")
            kept_bar = pair_ohlc.get(kept, {}).get(ref)
            spun_bar = pair_ohlc.get(spun, {}).get(ref)
            if kept_bar is None or spun_bar is None:
                violations.append(
                    Violation(where, f"missing cache opens on {ref} for factor")
                )
                continue
            recomputed = (kept_bar[0] + spun_bar[0]) / kept_bar[0]
            try:
                stated = float(action.get("factor"))
            except (TypeError, ValueError):
                continue
            if recomputed != stated:
                violations.append(
                    Violation(
                        where,
                        f"factor mismatch: manifest={stated!r} "
                        f"recomputed={recomputed!r}",
                    )
                )

    for code, entry in frames_meta.items():
        if not isinstance(entry, dict):
            violations.append(Violation(code, "invalid frame entry"))
            continue
        loaded = frames.get(code)
        if loaded is None:
            continue
        if not loaded.rows:
            violations.append(Violation(code, "empty frame"))
            continue
        expected_sha = entry.get("sha256")
        actual_sha = _sha256(loaded.raw)
        if expected_sha != actual_sha:
            violations.append(
                Violation(
                    code,
                    f"sha256 mismatch: manifest={expected_sha!r} file={actual_sha!r}",
                )
            )
        expected_rows = entry.get("rows")
        if expected_rows != len(loaded.rows):
            violations.append(
                Violation(
                    code,
                    f"row count mismatch: manifest={expected_rows!r} "
                    f"file={len(loaded.rows)}",
                )
            )

        segs = segments_by_code.get(code) or []
        if not isinstance(segs, list):
            segs = []
        coin_actions = _spin_offs_for_code(actions, code)
        dates: list[str] = []
        for i, row in enumerate(loaded.rows):
            loc = f"{code}:{row.date or f'row{i}'}"
            violations.extend(_require_calendar_date(row.date, where=loc))
            if not _finite_positive(row.open):
                violations.append(Violation(loc, f"open not finite/>0: {row.open!r}"))
            if not _finite_positive(row.high):
                violations.append(Violation(loc, f"high not finite/>0: {row.high!r}"))
            if not _finite_positive(row.low):
                violations.append(Violation(loc, f"low not finite/>0: {row.low!r}"))
            if not _finite_positive(row.close):
                violations.append(Violation(loc, f"close not finite/>0: {row.close!r}"))
            if not _finite_nonnegative(row.volume):
                violations.append(
                    Violation(loc, f"volume not finite/>=0: {row.volume!r}")
                )
            if (
                _finite_positive(row.open)
                and _finite_positive(row.high)
                and _finite_positive(row.low)
                and _finite_positive(row.close)
            ):
                if row.low > min(row.open, row.close):
                    violations.append(
                        Violation(
                            loc,
                            f"low > min(open, close): low={row.low} "
                            f"open={row.open} close={row.close}",
                        )
                    )
                if row.high < max(row.open, row.close):
                    violations.append(
                        Violation(
                            loc,
                            f"high < max(open, close): high={row.high} "
                            f"open={row.open} close={row.close}",
                        )
                    )
            if row.date:
                if row.date < start_date or row.date > end_date:
                    violations.append(
                        Violation(
                            loc,
                            f"date out of policy range "
                            f"[{start_date}..{end_date}]: {row.date}",
                        )
                    )
                dates.append(row.date)

            # Independent close recomputation.
            if cache_error is None and row.date and _DATE_RE.fullmatch(row.date):
                pair = _pair_for_day(segs, row.date)
                if not pair:
                    violations.append(Violation(loc, "no source_segments pair"))
                else:
                    raw = pair_ohlc.get(pair, {}).get(row.date)
                    if raw is None:
                        violations.append(
                            Violation(loc, f"missing cache bar for {pair}")
                        )
                    else:
                        converted = bool(
                            next(
                                (
                                    seg.get("converted")
                                    for seg in segs
                                    if isinstance(seg, dict)
                                    and str(seg.get("first_date") or "")
                                    <= row.date
                                    <= str(seg.get("last_date") or "")
                                ),
                                False,
                            )
                        )
                        if converted:
                            btc = pair_ohlc.get("BTCUSDT", {}).get(row.date)
                            if btc is None:
                                violations.append(
                                    Violation(loc, "missing BTCUSDT for conversion")
                                )
                            else:
                                base_close = raw[1] * btc[1]
                                expected = _apply_spin_off_factors(
                                    base_close, coin_actions, row.date
                                )
                                if row.close != expected:
                                    violations.append(
                                        Violation(
                                            loc,
                                            f"close mismatch: frame={row.close!r} "
                                            f"recomputed={expected!r}",
                                        )
                                    )
                        else:
                            expected = _apply_spin_off_factors(
                                raw[1], coin_actions, row.date
                            )
                            if row.close != expected:
                                violations.append(
                                    Violation(
                                        loc,
                                        f"close mismatch: frame={row.close!r} "
                                        f"recomputed={expected!r}",
                                    )
                                )

        if len(dates) != len(set(dates)):
            violations.append(Violation(code, "duplicate dates"))
        if dates != sorted(dates):
            violations.append(Violation(code, "dates not ascending"))

        # Jump check from consecutive frame rows.
        for prev, cur in zip(loaded.rows, loaded.rows[1:]):
            if not prev.date or not cur.date:
                continue
            if _require_calendar_date(prev.date, where=code) or _require_calendar_date(
                cur.date, where=code
            ):
                continue
            prev_pair = _pair_for_day(segs, prev.date)
            cur_pair = _pair_for_day(segs, cur.date)
            gap_days = (
                date_cls.fromisoformat(cur.date) - date_cls.fromisoformat(prev.date)
            ).days
            if gap_days <= 1 and prev_pair == cur_pair:
                continue
            if prev.close == 0 or not math.isfinite(prev.close):
                violations.append(
                    Violation(f"{code}:{cur.date}", "prev close not usable for jump")
                )
                continue
            ratio = cur.open / prev.close
            if abs(ratio - 1.0) <= _SEAM_RATIO_FLAG:
                continue
            matched = False
            cmc = code.removesuffix("-USDT")
            for action in actions:
                if not isinstance(action, dict):
                    continue
                if (action.get("cmc_symbol") or "").upper() != cmc.upper():
                    continue
                last_pre = str(action.get("last_pre_date") or "")
                if prev.date <= last_pre < cur.date:
                    matched = True
                    break
            if not matched:
                violations.append(
                    Violation(
                        f"jump:{code}:{prev.date}->{cur.date}",
                        f"|ratio-1|={abs(ratio - 1.0)!r} exceeds {_SEAM_RATIO_FLAG} "
                        f"without matching corporate_actions "
                        f"(need prev_date<=last_pre_date<cur_date)",
                    )
                )

        # Missing calendar days between first and last row.
        if dates and cache_error is None:
            first = date_cls.fromisoformat(dates[0])
            last = date_cls.fromisoformat(dates[-1])
            present = set(dates)
            coin_pairs = {
                str(seg.get("pair") or "")
                for seg in segs
                if isinstance(seg, dict) and seg.get("pair")
            }
            cur = first + timedelta(days=1)
            while cur < last:
                day = cur.isoformat()
                if day not in present:
                    explained = (code, day) in mixed_keys or any(
                        (pair, day) in excluded_keys for pair in coin_pairs
                    )
                    if not explained:
                        spanning = [
                            str(seg.get("pair") or "")
                            for seg in segs
                            if isinstance(seg, dict)
                            and str(seg.get("first_date") or "")
                            <= day
                            <= str(seg.get("last_date") or "")
                            and seg.get("pair")
                        ]
                        if spanning:
                            pairs_to_check = spanning
                        else:
                            prev_pair, next_pair = _adjacent_pairs(segs, day)
                            pairs_to_check = [
                                p for p in (prev_pair, next_pair) if p
                            ]
                        if not pairs_to_check:
                            violations.append(
                                Violation(
                                    f"{code}:{day}",
                                    "unexplained gap (no source pair)",
                                )
                            )
                        elif any(
                            day in pair_ohlc.get(pair, {})
                            for pair in pairs_to_check
                        ):
                            violations.append(
                                Violation(
                                    f"{code}:{day}",
                                    "unexplained gap: cache has bar for "
                                    f"{pairs_to_check} without excluded/"
                                    "mixed provenance",
                                )
                            )
                cur += timedelta(days=1)

    # Benchmark checks.
    bench_entry = manifest.get("benchmark_input")
    btc_frame = frames.get("BTC-USDT")
    if isinstance(bench_entry, dict) and isinstance(bench_entry.get("path"), str):
        bpath = snapshot_dir / bench_entry["path"]
        if not bpath.is_file():
            violations.append(
                Violation("benchmark", f"missing file {bench_entry['path']}")
            )
        else:
            raw = bpath.read_bytes()
            actual_sha = _sha256(raw)
            expected_sha = bench_entry.get("sha256")
            if expected_sha != actual_sha:
                violations.append(
                    Violation(
                        "benchmark",
                        f"sha256 mismatch: manifest={expected_sha!r} "
                        f"file={actual_sha!r}",
                    )
                )
            reader = csv.DictReader(raw.decode("utf-8").splitlines())
            bdates: list[str] = []
            bcloses: dict[str, float] = {}
            if reader.fieldnames and "date" in reader.fieldnames:
                for i, row in enumerate(reader, start=2):
                    where = f"benchmark:line{i}"
                    d = (row.get("date") or "").strip()
                    violations.extend(_require_calendar_date(d, where=where))
                    if d:
                        if d < start_date or d > end_date:
                            violations.append(
                                Violation(
                                    "benchmark",
                                    f"date out of policy range: {d}",
                                )
                            )
                        bdates.append(d)
                    try:
                        open_v = float(row.get("open"))  # type: ignore[arg-type]
                        close_v = float(row.get("close"))  # type: ignore[arg-type]
                    except (TypeError, ValueError):
                        violations.append(
                            Violation(where, "open/close not numeric")
                        )
                        continue
                    if not _finite_positive(open_v):
                        violations.append(
                            Violation(where, f"open not finite/>0: {open_v!r}")
                        )
                    if not _finite_positive(close_v):
                        violations.append(
                            Violation(where, f"close not finite/>0: {close_v!r}")
                        )
                    if d:
                        bcloses[d] = close_v
                if len(bdates) != len(set(bdates)):
                    violations.append(Violation("benchmark", "duplicate dates"))
                if bdates != sorted(bdates):
                    violations.append(Violation("benchmark", "dates not ascending"))
            if btc_frame is not None:
                frame_dates = [r.date for r in btc_frame.rows]
                frame_closes = {r.date: r.close for r in btc_frame.rows}
                if bdates != frame_dates:
                    violations.append(
                        Violation(
                            "benchmark",
                            "dates do not equal BTC-USDT frame dates",
                        )
                    )
                for d, close_v in bcloses.items():
                    if d in frame_closes and close_v != frame_closes[d]:
                        violations.append(
                            Violation(
                                f"benchmark:{d}",
                                f"close {close_v!r} != BTC-USDT frame "
                                f"{frame_closes[d]!r}",
                            )
                        )
    return violations


def _pair_on_date(segments: list[dict], day: str) -> str:
    for seg in segments:
        first = seg.get("first_date") or ""
        last = seg.get("last_date") or ""
        if first <= day <= last:
            return str(seg.get("pair") or "?")
    return "?"


def _has_gap_between(dates_set: set[str], prev: str, cur: str) -> bool:
    """True if any calendar day strictly between prev and cur is missing."""
    a = date_cls.fromisoformat(prev)
    b = date_cls.fromisoformat(cur)
    day = a + timedelta(days=1)
    while day < b:
        if day.isoformat() not in dates_set:
            return True
        day += timedelta(days=1)
    return False


def top_abs_returns(
    frames: dict[str, LoadedFrame],
    provenance: dict,
    *,
    n: int = 20,
) -> list[ReturnHit]:
    segments_by_code = provenance.get("source_segments") or {}
    hits: list[ReturnHit] = []
    for code, loaded in frames.items():
        if len(loaded.rows) < 2:
            continue
        dates_set = {r.date for r in loaded.rows}
        segs = segments_by_code.get(code) or []
        if not isinstance(segs, list):
            segs = []
        for prev, cur in zip(loaded.rows, loaded.rows[1:]):
            if prev.close == 0 or not math.isfinite(prev.close) or not math.isfinite(
                cur.close
            ):
                continue
            ret = cur.close / prev.close - 1.0
            hits.append(
                ReturnHit(
                    abs_return=abs(ret),
                    ret=ret,
                    date=cur.date,
                    code=code,
                    prev_date=prev.date,
                    prev_pair=_pair_on_date(segs, prev.date),
                    pair=_pair_on_date(segs, cur.date),
                    across_gap=_has_gap_between(dates_set, prev.date, cur.date),
                )
            )
    hits.sort(key=lambda h: h.abs_return, reverse=True)
    return hits[:n]


def pair_has_cached_bar_on(
    pair: str,
    day: str,
    *,
    cache_dir: Path,
    cutoff_utc: datetime,  # noqa: ARG001 — kept for call-site compatibility
) -> bool:
    """Return True if ``pair`` has a daily bar on ``day`` in the offline cache."""
    try:
        bars = _audit_load_pair_ohlc(
            pair,
            cache_dir=cache_dir,
            start_date=day,
            end_date=day,
        )
    except (AuditError, ba.ArchiveError):
        return False
    return day in bars


def early_ended_pairs(
    provenance: dict,
    end_date: str,
    *,
    cache_dir: Path,
    cutoff_utc: datetime,
) -> list[tuple[str, str, str]]:
    """Return (code, pair, D) when source pair on D has no cache bar on D+1.

    D is a segment ``last_date`` with D < end_date. A source switch where the
    retired pair still has a bar on D+1 in the offline cache is not reported.
    A missing D+1 bar (or next bar later than D+1) is reported.
    """
    out: list[tuple[str, str, str]] = []
    segments_by_code = provenance.get("source_segments") or {}
    for code in sorted(segments_by_code):
        segs = segments_by_code[code]
        if not isinstance(segs, list):
            continue
        for seg in segs:
            if not isinstance(seg, dict):
                continue
            last = seg.get("last_date") or ""
            pair = seg.get("pair") or ""
            if not last or not pair or last >= end_date:
                continue
            next_day = (
                date_cls.fromisoformat(last) + timedelta(days=1)
            ).isoformat()
            if pair_has_cached_bar_on(
                pair, next_day, cache_dir=cache_dir, cutoff_utc=cutoff_utc
            ):
                continue
            out.append((code, pair, last))
    return out


def print_audit_report(
    snapshot_dir: Path,
    *,
    policy: ScreeningPolicy = SCREENING,
    frames: dict[str, LoadedFrame] | None = None,
    manifest: dict | None = None,
    cache_dir: Path | None = None,
) -> None:
    """Print soft report sections (never fails the audit by itself)."""
    _start_date, end_date, cutoff_utc = policy_dates(policy)
    if manifest is None:
        manifest = load_manifest(snapshot_dir)
    if frames is None:
        frames = load_frames(snapshot_dir, manifest)
    provenance = manifest.get("provenance") or {}
    if not isinstance(provenance, dict):
        provenance = {}
    cache = cache_dir if cache_dir is not None else ba.default_cache_dir()

    print("--- top 20 |close-to-close returns| ---")
    for hit in top_abs_returns(frames, provenance, n=20):
        gap = " across gap" if hit.across_gap else ""
        print(
            f"{hit.date} {hit.code} |r|={repr(hit.abs_return)} r={repr(hit.ret)} "
            f"pairs={hit.prev_pair}->{hit.pair}{gap}"
        )

    print("--- seams ---")
    seams = provenance.get("seams") or []
    print(json.dumps(seams, indent=2, sort_keys=True) if seams else "(none)")

    print("--- gaps ---")
    gaps = provenance.get("gaps") or {}
    print(json.dumps(gaps, indent=2, sort_keys=True) if gaps else "(none)")

    print("--- corporate_action_mixed_bars ---")
    mixed = provenance.get("corporate_action_mixed_bars") or []
    print(json.dumps(mixed, indent=2, sort_keys=True) if mixed else "(none)")

    print("--- excluded_first_bars ---")
    excluded = provenance.get("excluded_first_bars") or []
    print(json.dumps(excluded, indent=2, sort_keys=True) if excluded else "(none)")

    print("--- corporate_actions ---")
    actions = provenance.get("corporate_actions") or []
    print(json.dumps(actions, indent=2, sort_keys=True) if actions else "(none)")

    print("--- early-ended pairs ---")
    early = early_ended_pairs(
        provenance,
        end_date,
        cache_dir=cache,
        cutoff_utc=cutoff_utc,
    )
    if not early:
        print("(none)")
    else:
        for code, pair, last in early:
            print(f"{code}: {pair} last_bar={last} (before end_date {end_date})")


def run_audit(
    snapshot_dir: Path,
    *,
    policy: ScreeningPolicy = SCREENING,
    cache_dir: Path | None = None,
    symbol_map_path: Path = _DEFAULT_SYMBOL_MAP,
    universe_path: Path = _DEFAULT_UNIVERSE,
) -> int:
    violations = hard_check_snapshot(
        snapshot_dir,
        policy=policy,
        cache_dir=cache_dir,
        symbol_map_path=symbol_map_path,
        universe_path=universe_path,
    )
    try:
        manifest = load_manifest(snapshot_dir)
        frames = load_frames(snapshot_dir, manifest)
    except AuditError:
        frames = {}
        manifest = {}

    print(f"snapshot: {snapshot_dir}")
    if violations:
        print(f"HARD CHECK FAILED ({len(violations)} violation(s)):")
        for v in violations:
            print(f"  [{v.where}] {v.message}")
    else:
        print("HARD CHECK PASSED")

    if frames and manifest:
        print_audit_report(
            snapshot_dir,
            policy=policy,
            frames=frames,
            manifest=manifest,
            cache_dir=cache_dir,
        )
    return 2 if violations else 0


# --- OKX cross-check ---------------------------------------------------------


class _OkxHistoryThrottle:
    """Stay under OKX history-candles IP rate limit (20 requests / 2 seconds)."""

    def __init__(
        self,
        *,
        max_requests: int = _OKX_HISTORY_RATE_LIMIT,
        window_s: float = _OKX_HISTORY_RATE_WINDOW_S,
        sleeper: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.max_requests = max_requests
        self.window_s = window_s
        self._sleeper = sleeper
        self._clock = clock
        self._timestamps: list[float] = []

    def wait(self) -> None:
        now = self._clock()
        self._timestamps = [t for t in self._timestamps if now - t < self.window_s]
        if len(self._timestamps) >= self.max_requests:
            sleep_for = self.window_s - (now - self._timestamps[0]) + 0.01
            if sleep_for > 0:
                self._sleeper(sleep_for)
            now = self._clock()
            self._timestamps = [
                t for t in self._timestamps if now - t < self.window_s
            ]
        self._timestamps.append(self._clock())


def load_okx_instid_map(instids_path: Path) -> dict[str, str]:
    """Load cmc_symbol -> okx_inst_id from ``okx_instids.csv`` only."""
    if not instids_path.is_file():
        raise AuditError(f"missing OKX instId map: {instids_path}")
    with instids_path.open(encoding="utf-8", newline="") as fh:
        reader = csv.DictReader(fh)
        mapping: dict[str, str] = {}
        for row in reader:
            sym = (row.get("cmc_symbol") or "").strip().upper()
            inst = (row.get("okx_inst_id") or "").strip()
            if sym and inst:
                mapping[sym] = inst
        return mapping


def code_to_cmc_symbol(code: str) -> str:
    return code.removesuffix("-USDT")


def default_okx_fetch_json(url: str) -> dict:
    last_exc: BaseException | None = None
    for attempt in range(_OKX_MAX_RETRIES):
        try:
            req = Request(url, headers={"User-Agent": "quant-lab-snapshot-audit/1"})
            with urlopen(req, timeout=60) as resp:  # noqa: S310 — public API
                payload = json.loads(resp.read().decode("utf-8"))
            if not isinstance(payload, dict):
                raise AuditError(f"OKX response is not an object: {url}")
            code = payload.get("code")
            if code not in (None, "0", 0):
                raise AuditError(
                    f"OKX business error code={code!r} msg={payload.get('msg')!r}"
                )
            return payload
        except HTTPError as exc:
            last_exc = exc
            if exc.code < 500:
                raise AuditError(f"HTTP {exc.code} for {url}") from exc
        except (URLError, TimeoutError, OSError, json.JSONDecodeError) as exc:
            last_exc = exc
        if attempt + 1 < _OKX_MAX_RETRIES:
            time.sleep(_OKX_BACKOFF[min(attempt, len(_OKX_BACKOFF) - 1)])
    raise AuditError(f"network failure after retries for {url}: {last_exc}")


def _ms_to_utc_date(ms: int) -> str:
    tm = datetime.fromtimestamp(ms / 1000.0, tz=timezone.utc)
    return tm.date().isoformat()


def fetch_okx_daily_closes(
    inst_id: str,
    *,
    start_date: str,
    end_date: str,
    fetch_json: FetchJson = default_okx_fetch_json,
    throttle: _OkxHistoryThrottle | None = None,
) -> dict[str, float]:
    """Fetch OKX spot daily closes with bar=1Dutc over [start_date, end_date].

    Uses the history-candles endpoint so multi-year ranges can be paginated.
    Requests are throttled to the documented IP limit (20 / 2 seconds).
    """
    limiter = throttle if throttle is not None else _OkxHistoryThrottle()
    start_ms = int(
        datetime.fromisoformat(start_date)
        .replace(tzinfo=timezone.utc)
        .timestamp()
        * 1000
    )
    # Exclusive upper bound just after end_date 00:00 so end_date bar is included.
    end_exclusive = date_cls.fromisoformat(end_date) + timedelta(days=1)
    end_ms = int(
        datetime(
            end_exclusive.year,
            end_exclusive.month,
            end_exclusive.day,
            tzinfo=timezone.utc,
        ).timestamp()
        * 1000
    )
    closes: dict[str, float] = {}
    after: str | None = str(end_ms)
    while True:
        params: dict[str, str] = {
            "instId": inst_id,
            "bar": _OKX_BAR,
            "limit": str(_OKX_LIMIT),
        }
        if after is not None:
            params["after"] = after
        url = f"{_OKX_HISTORY_CANDLES_URL}?{urlencode(params)}"
        limiter.wait()
        payload = fetch_json(url)
        data = payload.get("data") or []
        if not isinstance(data, list) or not data:
            break
        oldest_ts: int | None = None
        for item in data:
            if not isinstance(item, list) or len(item) < 5:
                continue
            ts = int(item[0])
            if ts < start_ms or ts >= end_ms:
                continue
            day = _ms_to_utc_date(ts)
            closes[day] = float(item[4])
            if oldest_ts is None or ts < oldest_ts:
                oldest_ts = ts
        if oldest_ts is None or oldest_ts <= start_ms:
            break
        # Paginate to earlier candles.
        after = str(oldest_ts)
        if len(data) < _OKX_LIMIT:
            break
    return closes


def _median(values: list[float]) -> float:
    ordered = sorted(values)
    n = len(ordered)
    mid = n // 2
    if n % 2:
        return ordered[mid]
    return (ordered[mid - 1] + ordered[mid]) / 2.0


def compare_code_closes(
    snap_closes: dict[str, float],
    okx_closes: dict[str, float],
) -> tuple[int, float | None, float | None, list[str]]:
    """Return overlap count, median |diff|, max |diff|, flagged days (>3%)."""
    diffs: list[tuple[str, float]] = []
    for day, snap_c in snap_closes.items():
        okx_c = okx_closes.get(day)
        if okx_c is None or okx_c == 0 or not math.isfinite(okx_c):
            continue
        if snap_c == 0 or not math.isfinite(snap_c):
            continue
        diff = abs(snap_c / okx_c - 1.0)
        diffs.append((day, diff))
    if not diffs:
        return 0, None, None, []
    values = [d for _day, d in diffs]
    flagged = [day for day, d in diffs if d > _DIFF_FLAG]
    return len(diffs), _median(values), max(values), flagged


def run_cross_check(
    snapshot_dir: Path,
    *,
    policy: ScreeningPolicy = SCREENING,
    okx_instids_path: Path = _DEFAULT_OKX_INSTIDS,
    fetch_json: FetchJson = default_okx_fetch_json,
    throttle: _OkxHistoryThrottle | None = None,
) -> int:
    start_date, end_date, _ = policy_dates(policy)
    print(f"snapshot: {snapshot_dir}")
    print(f"OKX instId map: {okx_instids_path}")
    print(
        f"OKX history-candles rate limit: {_OKX_HISTORY_RATE_LIMIT} requests / "
        f"{_OKX_HISTORY_RATE_WINDOW_S:g} seconds (IP); docs: {_OKX_HISTORY_DOCS}"
    )

    try:
        mapping = load_okx_instid_map(okx_instids_path)
        manifest = load_manifest(snapshot_dir)
        frames = load_frames(snapshot_dir, manifest)
    except AuditError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    provenance = manifest.get("provenance") or {}
    actions = provenance.get("corporate_actions") or []
    if not isinstance(actions, list):
        actions = []

    limiter = throttle if throttle is not None else _OkxHistoryThrottle()
    rows: list[CrossCheckRow] = []
    try:
        for code in sorted(frames):
            cmc = code_to_cmc_symbol(code)
            inst = mapping.get(cmc)
            if not inst:
                rows.append(
                    CrossCheckRow(
                        code=code,
                        okx_inst_id="",
                        okx_first="",
                        okx_last="",
                        overlap_days=0,
                        median_diff=None,
                        max_diff=None,
                        flagged_days=[],
                        note="no OKX mapping",
                    )
                )
                continue
            okx_closes = fetch_okx_daily_closes(
                inst,
                start_date=start_date,
                end_date=end_date,
                fetch_json=fetch_json,
                throttle=limiter,
            )
            if not okx_closes:
                rows.append(
                    CrossCheckRow(
                        code=code,
                        okx_inst_id=inst,
                        okx_first="",
                        okx_last="",
                        overlap_days=0,
                        median_diff=None,
                        max_diff=None,
                        flagged_days=[],
                        note="OKX returned no bars",
                    )
                )
                continue
            okx_first = min(okx_closes)
            okx_last = max(okx_closes)
            coin_actions = _spin_offs_for_code(actions, code)
            snap_closes = {
                r.date: (
                    _strip_spin_off_factors(r.close, coin_actions, r.date)
                    if coin_actions
                    else r.close
                )
                for r in frames[code].rows
            }
            overlap, med, mx, flagged = compare_code_closes(snap_closes, okx_closes)
            note = "spin-off factor removed" if coin_actions else ""
            rows.append(
                CrossCheckRow(
                    code=code,
                    okx_inst_id=inst,
                    okx_first=okx_first,
                    okx_last=okx_last,
                    overlap_days=overlap,
                    median_diff=med,
                    max_diff=mx,
                    flagged_days=flagged,
                    note=note,
                )
            )
    except AuditError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    print(
        "code\tOKX instId\tOKX first\tOKX last\toverlap\t"
        "median_diff\tmax_diff\tflagged_days\tnote"
    )
    for r in rows:
        med = "" if r.median_diff is None else repr(r.median_diff)
        mx = "" if r.max_diff is None else repr(r.max_diff)
        flagged = ",".join(r.flagged_days) if r.flagged_days else ""
        print(
            f"{r.code}\t{r.okx_inst_id}\t{r.okx_first}\t{r.okx_last}\t"
            f"{r.overlap_days}\t{med}\t{mx}\t{flagged}\t{r.note}"
        )
    return 0


# --- Binance 1h halt report --------------------------------------------------


def hourly_cache_dir(cache_dir: Path) -> Path:
    """Return ``<binance cache>/1h`` — 1h zips and listings live only here."""
    return cache_dir / _HALT_INTERVAL


def iter_dates_inclusive(start_date: str, end_date: str) -> list[str]:
    start = date_cls.fromisoformat(start_date)
    end = date_cls.fromisoformat(end_date)
    if start > end:
        raise ValueError(f"start_date {start_date} is after end_date {end_date}")
    out: list[str] = []
    cur = start
    while cur <= end:
        out.append(cur.isoformat())
        cur += timedelta(days=1)
    return out


def count_hourly_bars_by_utc_day(zip_path: Path) -> dict[str, int]:
    """Count 1h bars per UTC calendar day inside a monthly kline zip."""
    counts: dict[str, int] = defaultdict(int)
    detected: ba.OpenTimeUnit | None = None
    with zipfile.ZipFile(zip_path) as zf:
        names = [n for n in zf.namelist() if n.endswith(".csv")]
        if not names:
            raise ba.ArchiveError(f"no CSV inside {zip_path.name}")
        with zf.open(names[0]) as raw:
            text = io.TextIOWrapper(raw, encoding="utf-8", newline="")
            reader = csv.reader(text)
            for row in reader:
                if not row:
                    continue
                if row[0].strip().lower() in ("open_time", "open time"):
                    continue
                unit = ba.detect_open_time_unit(row[0])
                if detected is None:
                    detected = unit
                elif unit != detected:
                    raise ba.ArchiveError(
                        f"mixed open-time units in {zip_path.name}: "
                        f"{detected} and {unit}"
                    )
                day = ba.open_time_to_utc_date(row[0], unit)
                counts[day] += 1
    return dict(counts)


def halt_label(btc_hours: int, eth_hours: int) -> str:
    """Return short-day label; append `` long`` when min hours < 19."""
    if btc_hours < _HALT_FULL_HOURS and eth_hours < _HALT_FULL_HOURS:
        base = "both short"
    else:
        base = "one pair short"
    if min(btc_hours, eth_hours) < _HALT_LONG_THRESHOLD:
        return f"{base} long"
    return base


def load_pair_hourly_counts(
    pair: str,
    *,
    from_month: str,
    to_month: str,
    hourly_cache: Path,
    fetch_bytes: FetchBytes,
) -> dict[str, int]:
    """List/download verified 1h zips under ``hourly_cache``; count bars/day."""
    keys = ba.list_monthly_zip_keys(
        pair,
        from_month=from_month,
        to_month=to_month,
        cache_dir=hourly_cache,
        fetch_bytes=fetch_bytes,
        offline=False,
        interval=_HALT_INTERVAL,
    )
    totals: dict[str, int] = defaultdict(int)
    for key in keys:
        zip_path = ba.download_zip_verified(
            key, hourly_cache, fetch_bytes=fetch_bytes, offline=False
        )
        for day, n in count_hourly_bars_by_utc_day(zip_path).items():
            totals[day] += n
    return dict(totals)


def run_halts(
    *,
    policy: ScreeningPolicy = SCREENING,
    cache_dir: Path | None = None,
    fetch_bytes: FetchBytes | None = None,
) -> int:
    """Download BTC/ETH 1h months for the policy window and print short days.

    Writes only under ``<cache_dir>/1h/``. Never touches the snapshot directory
    or the 1d cache tree. Exit 0 on success; 2 on network/checksum failures.
    """
    start_date, end_date, _cutoff = policy_dates(policy)
    from_month = start_date[:7]
    to_month = end_date[:7]
    root = cache_dir if cache_dir is not None else ba.default_cache_dir()
    hourly_cache = hourly_cache_dir(root)
    fetch = fetch_bytes or ba.default_fetch_bytes

    print(f"halts: pairs={','.join(_HALT_PAIRS)} interval={_HALT_INTERVAL}")
    print(f"date range: {start_date} .. {end_date} (months {from_month}..{to_month})")
    print(f"1h cache: {hourly_cache}")

    try:
        counts: dict[str, dict[str, int]] = {}
        for pair in _HALT_PAIRS:
            counts[pair] = load_pair_hourly_counts(
                pair,
                from_month=from_month,
                to_month=to_month,
                hourly_cache=hourly_cache,
                fetch_bytes=fetch,
            )
    except (ba.ArchiveError, ValueError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    print(
        "date\tBTCUSDT_hours\tETHUSDT_hours\tlabel "
        f"(short if <{_HALT_FULL_HOURS}; long if min<{_HALT_LONG_THRESHOLD})"
    )
    for day in iter_dates_inclusive(start_date, end_date):
        btc_n = counts["BTCUSDT"].get(day, 0)
        eth_n = counts["ETHUSDT"].get(day, 0)
        if btc_n >= _HALT_FULL_HOURS and eth_n >= _HALT_FULL_HOURS:
            continue
        print(f"{day}\t{btc_n}\t{eth_n}\t{halt_label(btc_n, eth_n)}")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m lab.research.snapshot_audit",
        description=(
            "Audit a Binance screening snapshot; optional OKX cross-check "
            "or Binance 1h halt report."
        ),
    )
    sub = parser.add_subparsers(dest="command", required=True)

    audit = sub.add_parser("audit", help="Offline hard checks + soft report.")
    audit.add_argument(
        "--snapshot",
        type=Path,
        default=None,
        help="Snapshot directory (default: binance_snapshot default path)",
    )
    audit.add_argument(
        "--cache-dir",
        type=Path,
        default=None,
        help="Offline Binance archive cache (default: binance_archive default)",
    )
    audit.add_argument(
        "--symbol-map",
        type=Path,
        default=_DEFAULT_SYMBOL_MAP,
        help="Binance symbol map CSV used for expected frame-code set",
    )
    audit.add_argument(
        "--universe",
        type=Path,
        default=_DEFAULT_UNIVERSE,
        help="CMC universe CSV paired with --symbol-map",
    )

    cross = sub.add_parser(
        "cross-check",
        help="Compare snapshot closes to OKX public 1Dutc candles.",
    )
    cross.add_argument(
        "--snapshot",
        type=Path,
        default=None,
        help="Snapshot directory (default: binance_snapshot default path)",
    )
    cross.add_argument(
        "--okx-instids",
        type=Path,
        default=_DEFAULT_OKX_INSTIDS,
        help="OKX instrument id map CSV (cmc_symbol,okx_inst_id,evidence)",
    )

    halts = sub.add_parser(
        "halts",
        help="Report UTC days with <24 BTCUSDT/ETHUSDT 1h bars (network ok).",
    )
    halts.add_argument(
        "--cache-dir",
        type=Path,
        default=None,
        help="Binance archive root; 1h data is stored under <cache>/1h/",
    )

    args = parser.parse_args(argv)

    if args.command == "halts":
        return run_halts(cache_dir=args.cache_dir)

    snapshot = args.snapshot or resolve_default_snapshot_dir()

    if args.command == "audit":
        try:
            return run_audit(
                snapshot,
                cache_dir=args.cache_dir,
                symbol_map_path=args.symbol_map,
                universe_path=args.universe,
            )
        except AuditError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 2
    if args.command == "cross-check":
        return run_cross_check(
            snapshot, okx_instids_path=args.okx_instids
        )
    parser.error(f"unknown command {args.command!r}")
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
