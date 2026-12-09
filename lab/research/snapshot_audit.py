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
from lab.research.binance_snapshot import (
    default_snapshot_dir,
    load_pair_bars_offline,
    policy_dates,
)
from lab.screening.policy import SCREENING, ScreeningPolicy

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


def hard_check_snapshot(
    snapshot_dir: Path,
    *,
    policy: ScreeningPolicy = SCREENING,
) -> list[Violation]:
    """Return every hard-check violation (empty means pass)."""
    start_date, end_date, _cutoff = policy_dates(policy)
    violations: list[Violation] = []
    try:
        manifest = load_manifest(snapshot_dir)
    except AuditError as exc:
        return [Violation("manifest", str(exc))]

    # Frame sha256 / row counts / OHLC / dates
    frames_meta = manifest.get("frames")
    if not isinstance(frames_meta, dict):
        violations.append(Violation("manifest", "frames must be an object"))
        frames_meta = {}

    try:
        frames = load_frames(snapshot_dir, manifest) if frames_meta else {}
    except AuditError as exc:
        violations.append(Violation("frames", str(exc)))
        frames = {}

    for code, entry in frames_meta.items():
        if not isinstance(entry, dict):
            violations.append(Violation(code, "invalid frame entry"))
            continue
        loaded = frames.get(code)
        if loaded is None:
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

        dates: list[str] = []
        for i, row in enumerate(loaded.rows):
            loc = f"{code}:{row.date or f'row{i}'}"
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
            if not row.date:
                violations.append(Violation(loc, "empty date"))
            else:
                if row.date < start_date or row.date > end_date:
                    violations.append(
                        Violation(
                            loc,
                            f"date out of policy range "
                            f"[{start_date}..{end_date}]: {row.date}",
                        )
                    )
                dates.append(row.date)

        if len(dates) != len(set(dates)):
            violations.append(Violation(code, "duplicate dates"))
        if dates != sorted(dates):
            violations.append(Violation(code, "dates not ascending"))

    # Benchmark sha256 / row count
    bench_entry = manifest.get("benchmark_input")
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
            # Count data rows (exclude header).
            lines = [ln for ln in raw.decode("utf-8").splitlines() if ln.strip()]
            data_rows = max(0, len(lines) - 1)
            if "rows" in bench_entry and bench_entry.get("rows") != data_rows:
                violations.append(
                    Violation(
                        "benchmark",
                        f"row count mismatch: manifest={bench_entry.get('rows')!r} "
                        f"file={data_rows}",
                    )
                )
            # Date range / uniqueness for benchmark
            reader = csv.DictReader(raw.decode("utf-8").splitlines())
            bdates: list[str] = []
            if reader.fieldnames and "date" in reader.fieldnames:
                for row in reader:
                    d = (row.get("date") or "").strip()
                    if not d:
                        continue
                    if d < start_date or d > end_date:
                        violations.append(
                            Violation(
                                "benchmark",
                                f"date out of policy range: {d}",
                            )
                        )
                    bdates.append(d)
                if len(bdates) != len(set(bdates)):
                    violations.append(Violation("benchmark", "duplicate dates"))
                if bdates != sorted(bdates):
                    violations.append(Violation("benchmark", "dates not ascending"))

    violations.extend(_hard_check_large_seams(manifest))
    return violations


def _cmc_for_seam_pairs(
    previous_pair: str,
    new_pair: str,
    source_segments: dict,
) -> str | None:
    """Return cmc_symbol for a seam from source_segments pair membership."""
    for code, segs in source_segments.items():
        if not isinstance(segs, list):
            continue
        pairs = {
            str(seg.get("pair") or "")
            for seg in segs
            if isinstance(seg, dict)
        }
        if previous_pair in pairs or new_pair in pairs:
            return str(code).removesuffix("-USDT")
    return None


def _hard_check_large_seams(manifest: dict) -> list[Violation]:
    """Flag |ratio-1| > 3% seams without a matching corporate_actions row."""
    provenance = manifest.get("provenance") or {}
    if not isinstance(provenance, dict):
        return []
    seams = provenance.get("seams") or []
    actions = provenance.get("corporate_actions") or []
    segments = provenance.get("source_segments") or {}
    if not isinstance(seams, list) or not isinstance(actions, list):
        return []
    if not isinstance(segments, dict):
        segments = {}

    violations: list[Violation] = []
    for seam in seams:
        if not isinstance(seam, dict):
            continue
        try:
            ratio = float(seam.get("ratio"))
        except (TypeError, ValueError):
            continue
        if abs(ratio - 1.0) <= _SEAM_RATIO_FLAG:
            continue
        prev_date = seam.get("previous_date") or ""
        seam_date = seam.get("date") or ""
        prev_pair = str(seam.get("previous_pair") or "")
        new_pair = str(seam.get("new_pair") or "")
        cmc = _cmc_for_seam_pairs(prev_pair, new_pair, segments)
        matched = False
        if cmc and prev_date and seam_date:
            for action in actions:
                if not isinstance(action, dict):
                    continue
                if (action.get("cmc_symbol") or "").upper() != cmc.upper():
                    continue
                last_pre = action.get("last_pre_date") or ""
                if prev_date <= last_pre < seam_date:
                    matched = True
                    break
        if not matched:
            violations.append(
                Violation(
                    f"seam:{seam_date}:{prev_pair}->{new_pair}",
                    f"|ratio-1|={abs(ratio - 1.0)!r} exceeds {_SEAM_RATIO_FLAG} "
                    f"without matching corporate_actions row "
                    f"(need cmc={cmc!r} with previous_date<=last_pre_date<date)",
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
    cutoff_utc: datetime,
) -> bool:
    """Return True if ``pair`` has a daily bar on ``day`` in the offline cache."""
    month = day[:7]
    try:
        bars = load_pair_bars_offline(
            pair,
            cache_dir=cache_dir,
            from_month=month,
            to_month=month,
            cutoff_utc=cutoff_utc,
        )
    except ba.ArchiveError:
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
) -> int:
    violations = hard_check_snapshot(snapshot_dir, policy=policy)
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


def bch_skip_from_date(manifest: dict) -> str | None:
    """Return BCH corporate-action reference_date if present."""
    provenance = manifest.get("provenance") or {}
    actions = provenance.get("corporate_actions") or []
    if not isinstance(actions, list):
        return None
    for action in actions:
        if not isinstance(action, dict):
            continue
        if (action.get("cmc_symbol") or "").upper() == "BCH":
            ref = action.get("reference_date")
            if isinstance(ref, str) and ref:
                return ref
    return None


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
    *,
    skip_from: str | None = None,
) -> tuple[int, float | None, float | None, list[str]]:
    """Return overlap count, median |diff|, max |diff|, flagged days (>3%)."""
    diffs: list[tuple[str, float]] = []
    for day, snap_c in snap_closes.items():
        if skip_from is not None and day >= skip_from:
            continue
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

    bch_skip = bch_skip_from_date(manifest)
    if bch_skip:
        print(
            f"Note: skipping BCH days >= {bch_skip} "
            "(corporate-action adjusted prices)."
        )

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
            snap_closes = {r.date: r.close for r in frames[code].rows}
            skip = bch_skip if cmc == "BCH" else None
            overlap, med, mx, flagged = compare_code_closes(
                snap_closes, okx_closes, skip_from=skip
            )
            note = ""
            if skip:
                note = f"BCH days>={skip} skipped"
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
            return run_audit(snapshot, cache_dir=args.cache_dir)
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
