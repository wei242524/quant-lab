"""Shared Binance Vision public-archive access (list, download, verify, parse).

Single copy used by coverage checks and snapshot builders. Fail-closed:
empty S3 listing means no data; network errors after retries and checksum
mismatches raise ``ArchiveError``.

Cache layout under ``cache_dir`` (``interval`` defaults to ``1d``)::

    <PAIR>-{interval}-YYYY-MM.zip
    <PAIR>-{interval}-YYYY-MM.zip.CHECKSUM   # raw remote checksum bytes
    _listings/<PAIR>.json                    # full monthly zip keys + fetched_at_utc

Callers that need another interval (e.g. ``1h``) pass ``interval=`` and typically
use a separate cache root such as ``<binance cache>/1h/`` so 1d files stay
untouched.
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import io
import json
import os
import re
import sys
import time
import xml.etree.ElementTree as ET
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Iterable, Literal
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

_REPO_ROOT = Path(__file__).resolve().parents[2]
_DEFAULT_CACHE = Path.home() / ".cache" / "quant-lab" / "binance"
_DEFAULT_SYMBOL_MAP = _REPO_ROOT / "lab" / "research" / "binance_symbol_map.csv"
_DEFAULT_CORPORATE_ACTIONS = (
    _REPO_ROOT / "lab" / "research" / "binance_corporate_actions.csv"
)

_S3_LIST_BASE = "https://s3-ap-northeast-1.amazonaws.com/data.binance.vision"
_DATA_BASE = "https://data.binance.vision"
_DEFAULT_INTERVAL = "1d"
_LIST_PREFIX_TMPL = "data/spot/monthly/klines/{pair}/{interval}/"
# Binance Vision monthly kline name: {PAIR}-{interval}-YYYY-MM.zip
_MONTH_IN_KEY_RE = re.compile(r"-([^-]+)-(\d{4})-(\d{2})\.zip$")
_MONTH_RE = re.compile(r"^\d{4}-\d{2}$")
_INTERVAL_RE = re.compile(r"^[0-9]+[a-zA-Z]+$")
_LISTINGS_DIRNAME = "_listings"

_MAX_RETRIES = 4
_BACKOFF_SECONDS = (0.5, 1.0, 2.0, 4.0)

# Magnitude bands for open_time integers (UTC epoch).
_MS_MIN = 10**12
_MS_MAX = 10**14  # exclusive upper for ms; us starts above this in practice
_US_MIN = 10**14
_US_MAX = 10**17

OpenTimeUnit = Literal["ms", "us"]
FetchBytes = Callable[[str], bytes]


class ArchiveError(Exception):
    """Fail-closed archive failure (network, checksum, parse, offline cache)."""


@dataclass(frozen=True)
class KlineParseResult:
    """Daily UTC dates from a monthly kline zip, plus detected open-time unit."""

    dates: frozenset[str]
    open_time_unit: OpenTimeUnit


@dataclass(frozen=True)
class PairListing:
    """Cached S3 listing for one spot pair."""

    pair: str
    keys: tuple[str, ...]
    fetched_at_utc: str


def default_cache_dir() -> Path:
    return _DEFAULT_CACHE


def parse_month(value: str, *, label: str = "month") -> str:
    """Validate and return a YYYY-MM month string."""
    text = (value or "").strip()
    if not _MONTH_RE.fullmatch(text):
        raise ValueError(f"{label} must be YYYY-MM, got {value!r}")
    year = int(text[:4])
    month = int(text[5:7])
    if month < 1 or month > 12:
        raise ValueError(f"{label} month out of range: {value!r}")
    if year < 2017 or year > 2100:
        raise ValueError(f"{label} year out of range: {value!r}")
    return text


def default_fetch_bytes(url: str) -> bytes:
    """HTTP GET with retries on network errors and 5xx. Failures raise ArchiveError."""
    last_exc: BaseException | None = None
    for attempt in range(_MAX_RETRIES):
        try:
            req = Request(url, headers={"User-Agent": "quant-lab-binance-archive/1"})
            with urlopen(req, timeout=60) as resp:  # noqa: S310 — public archive
                return resp.read()
        except HTTPError as exc:
            last_exc = exc
            if exc.code < 500:
                raise ArchiveError(f"HTTP {exc.code} for {url}") from exc
        except (URLError, TimeoutError, OSError) as exc:
            last_exc = exc
        if attempt + 1 < _MAX_RETRIES:
            time.sleep(_BACKOFF_SECONDS[min(attempt, len(_BACKOFF_SECONDS) - 1)])
    raise ArchiveError(f"network failure after retries for {url}: {last_exc}")


def _utc_now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _atomic_write_bytes(path: Path, data: bytes) -> None:
    """Write ``data`` to ``path`` via temp file + rename (crash-safe)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    try:
        tmp.write_bytes(data)
        os.replace(tmp, path)
    except Exception:
        if tmp.exists():
            tmp.unlink(missing_ok=True)
        raise


def _atomic_write_text(path: Path, text: str) -> None:
    _atomic_write_bytes(path, text.encode("utf-8"))


def checksum_path_for_zip(zip_path: Path) -> Path:
    """Path of the cached raw ``.CHECKSUM`` file next to a zip."""
    return Path(f"{zip_path}.CHECKSUM")


def listing_path(cache_dir: Path, pair: str) -> Path:
    return cache_dir / _LISTINGS_DIRNAME / f"{pair}.json"


def load_pair_listing(cache_dir: Path, pair: str) -> PairListing:
    """Load a stored listing; missing/invalid files raise ArchiveError."""
    path = listing_path(cache_dir, pair)
    if not path.is_file():
        raise ArchiveError(f"offline: missing listing for {pair}: {path}")
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise ArchiveError(f"offline: invalid listing for {pair}: {exc}") from exc
    if not isinstance(payload, dict):
        raise ArchiveError(f"offline: invalid listing for {pair}: not an object")
    keys_raw = payload.get("keys")
    fetched = payload.get("fetched_at_utc")
    if not isinstance(keys_raw, list) or not all(isinstance(k, str) for k in keys_raw):
        raise ArchiveError(f"offline: invalid listing keys for {pair}")
    if not isinstance(fetched, str) or not fetched.strip():
        raise ArchiveError(f"offline: invalid fetched_at_utc for {pair}")
    return PairListing(
        pair=str(payload.get("pair") or pair),
        keys=tuple(keys_raw),
        fetched_at_utc=fetched.strip(),
    )


def save_pair_listing(
    cache_dir: Path,
    pair: str,
    keys: Iterable[str],
    *,
    fetched_at_utc: str | None = None,
) -> Path:
    """Atomically store the full monthly-zip listing for ``pair``."""
    path = listing_path(cache_dir, pair)
    unique_keys = sorted(set(keys))
    body = {
        "pair": pair,
        "fetched_at_utc": fetched_at_utc or _utc_now_iso(),
        "keys": unique_keys,
    }
    _atomic_write_text(path, json.dumps(body, indent=2, sort_keys=True) + "\n")
    return path


def _strip_s3_xmlns(xml_text: str) -> str:
    return re.sub(r'\sxmlns="[^"]+"', "", xml_text, count=1)


def parse_s3_list_xml(xml_text: str) -> tuple[list[str], bool, str | None]:
    """Parse a Binance Vision S3 ListBucketResult.

    Returns:
        (keys, is_truncated, next_marker)
    """
    root = ET.fromstring(_strip_s3_xmlns(xml_text))
    keys: list[str] = []
    for contents in root.findall("Contents"):
        key_el = contents.find("Key")
        if key_el is not None and key_el.text:
            keys.append(key_el.text)
    truncated_el = root.find("IsTruncated")
    is_truncated = (truncated_el.text or "").strip().lower() == "true"
    next_marker: str | None = None
    next_el = root.find("NextMarker")
    if next_el is not None and next_el.text:
        next_marker = next_el.text
    elif is_truncated and keys:
        next_marker = keys[-1]
    return keys, is_truncated, next_marker


def normalize_interval(interval: str) -> str:
    """Validate a Binance Vision kline interval token (default callers use ``1d``)."""
    text = (interval or "").strip()
    if not _INTERVAL_RE.fullmatch(text):
        raise ValueError(f"interval must look like 1d/1h, got {interval!r}")
    return text


def month_from_zip_key(key: str) -> str | None:
    """Return YYYY-MM from a Binance Vision monthly kline key, or None."""
    match = _MONTH_IN_KEY_RE.search(Path(key).name)
    if not match:
        return None
    return f"{match.group(2)}-{match.group(3)}"


def interval_from_zip_key(key: str) -> str | None:
    """Return the interval token from a monthly kline zip key, or None."""
    match = _MONTH_IN_KEY_RE.search(Path(key).name)
    if not match:
        return None
    return match.group(1)


def filter_keys_to_month_range(
    keys: Iterable[str],
    from_month: str,
    to_month: str,
) -> list[str]:
    """Keep only monthly zips whose YYYY-MM falls in ``from_month``..``to_month`` inclusive."""
    start = parse_month(from_month, label="from_month")
    end = parse_month(to_month, label="to_month")
    if start > end:
        raise ValueError(f"from_month {start} is after to_month {end}")
    kept: list[str] = []
    for key in keys:
        month = month_from_zip_key(key)
        if month is None:
            continue
        if start <= month <= end:
            kept.append(key)
    return sorted(set(kept))


def _fetch_all_monthly_zip_keys(
    pair: str,
    fetch_bytes: FetchBytes,
    *,
    interval: str = _DEFAULT_INTERVAL,
) -> list[str]:
    """List every monthly kline .zip key for a pair/interval from the network."""
    prefix = _LIST_PREFIX_TMPL.format(
        pair=pair, interval=normalize_interval(interval)
    )
    marker: str | None = None
    all_keys: list[str] = []
    while True:
        params: dict[str, str] = {"delimiter": "/", "prefix": prefix}
        if marker:
            params["marker"] = marker
        url = f"{_S3_LIST_BASE}?{urlencode(params)}"
        xml_text = fetch_bytes(url).decode("utf-8")
        keys, truncated, next_marker = parse_s3_list_xml(xml_text)
        for key in keys:
            if key.endswith(".zip"):
                all_keys.append(key)
        if not truncated:
            break
        if not next_marker:
            raise ArchiveError(f"S3 listing truncated without marker for {pair}")
        marker = next_marker
    return sorted(set(all_keys))


def list_monthly_zip_keys(
    pair: str,
    *,
    from_month: str,
    to_month: str,
    cache_dir: Path | None = None,
    fetch_bytes: FetchBytes | None = None,
    offline: bool = False,
    interval: str = _DEFAULT_INTERVAL,
) -> list[str]:
    """List monthly kline .zip keys for a spot pair (empty = no data).

    ``interval`` defaults to ``1d`` (unchanged 1d listing/download behavior).
    Only months inside ``from_month``..``to_month`` (inclusive) are returned.

    Online (default): always lists from the network. When ``cache_dir`` is set,
    the full (unfiltered) key list is stored under ``_listings/<PAIR>.json``.

    Offline: never calls the network; requires a stored listing under ``cache_dir``.
    """
    start = parse_month(from_month, label="from_month")
    end = parse_month(to_month, label="to_month")
    if start > end:
        raise ValueError(f"from_month {start} is after to_month {end}")
    interval_norm = normalize_interval(interval)

    if offline:
        if cache_dir is None:
            raise ArchiveError("offline listing requires cache_dir")
        listing = load_pair_listing(cache_dir, pair)
        for key in listing.keys:
            key_interval = interval_from_zip_key(key)
            if key_interval != interval_norm:
                raise ArchiveError(
                    f"offline listing for {pair}: key {key!r} interval "
                    f"{key_interval!r} != requested {interval_norm!r}"
                )
        return filter_keys_to_month_range(listing.keys, start, end)

    fetch = fetch_bytes or default_fetch_bytes
    all_keys = _fetch_all_monthly_zip_keys(pair, fetch, interval=interval_norm)
    if cache_dir is not None:
        save_pair_listing(cache_dir, pair, all_keys)
    return filter_keys_to_month_range(all_keys, start, end)


def parse_checksum_file(text: str, zip_name: str) -> str:
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        parts = line.split()
        if len(parts) >= 2 and parts[-1].endswith(zip_name):
            return parts[0].lower()
        if len(parts) == 1 and len(parts[0]) == 64:
            return parts[0].lower()
    raise ArchiveError(f"could not parse CHECKSUM for {zip_name}")


def _verify_zip_digest(zip_path: Path, expected: str, zip_name: str) -> None:
    digest = hashlib.sha256(zip_path.read_bytes()).hexdigest()
    if digest != expected:
        raise ArchiveError(
            f"checksum mismatch for {zip_name}: expected {expected}, got {digest}"
        )


def download_zip_verified(
    key: str,
    cache_dir: Path,
    *,
    fetch_bytes: FetchBytes | None = None,
    offline: bool = False,
) -> Path:
    """Download a monthly zip + CHECKSUM, verify sha256, cache under cache_dir."""
    path, _status = download_zip_with_status(
        key, cache_dir, fetch_bytes=fetch_bytes, offline=offline
    )
    return path


def download_zip_with_status(
    key: str,
    cache_dir: Path,
    *,
    fetch_bytes: FetchBytes | None = None,
    offline: bool = False,
) -> tuple[Path, Literal["cached", "downloaded"]]:
    """Ensure a verified monthly zip is in ``cache_dir``; report cache vs download.

    Online: prefer local zip + local checksum (no network). If the zip is cached
    without a local checksum, fetch the remote checksum once, verify, and store
    it. Otherwise download zip + checksum.

    Offline: never calls ``fetch_bytes``. Missing zip/checksum or mismatch raise.
    """
    zip_name = Path(key).name
    dest = cache_dir / zip_name
    checksum_dest = checksum_path_for_zip(dest)
    cache_dir.mkdir(parents=True, exist_ok=True)

    if offline:
        if not dest.is_file():
            raise ArchiveError(f"offline: missing zip for {zip_name}: {dest}")
        if not checksum_dest.is_file():
            raise ArchiveError(
                f"offline: missing local checksum for {zip_name}: {checksum_dest}"
            )
        expected = parse_checksum_file(
            checksum_dest.read_text(encoding="utf-8", errors="replace"),
            zip_name,
        )
        _verify_zip_digest(dest, expected, zip_name)
        return dest, "cached"

    fetch = fetch_bytes or default_fetch_bytes
    checksum_url = f"{_DATA_BASE}/{key}.CHECKSUM"
    zip_url = f"{_DATA_BASE}/{key}"

    if dest.is_file() and checksum_dest.is_file():
        expected = parse_checksum_file(
            checksum_dest.read_text(encoding="utf-8", errors="replace"),
            zip_name,
        )
        digest = hashlib.sha256(dest.read_bytes()).hexdigest()
        if digest == expected:
            return dest, "cached"
        dest.unlink()
        checksum_dest.unlink(missing_ok=True)

    if dest.is_file() and not checksum_dest.is_file():
        checksum_bytes = fetch(checksum_url)
        expected = parse_checksum_file(
            checksum_bytes.decode("utf-8", errors="replace"),
            zip_name,
        )
        digest = hashlib.sha256(dest.read_bytes()).hexdigest()
        if digest == expected:
            _atomic_write_bytes(checksum_dest, checksum_bytes)
            return dest, "cached"
        dest.unlink()

    checksum_bytes = fetch(checksum_url)
    expected = parse_checksum_file(
        checksum_bytes.decode("utf-8", errors="replace"),
        zip_name,
    )
    payload = fetch(zip_url)
    digest = hashlib.sha256(payload).hexdigest()
    if digest != expected:
        raise ArchiveError(
            f"checksum mismatch for {zip_name}: expected {expected}, got {digest}"
        )
    _atomic_write_bytes(dest, payload)
    _atomic_write_bytes(checksum_dest, checksum_bytes)
    return dest, "downloaded"


def detect_open_time_unit(open_time: int | float | str) -> OpenTimeUnit:
    """Detect whether an open_time integer is milliseconds or microseconds."""
    try:
        value = int(float(open_time))
    except (TypeError, ValueError) as exc:
        raise ArchiveError(f"non-numeric open time: {open_time!r}") from exc
    if _MS_MIN <= value < _MS_MAX:
        return "ms"
    if _US_MIN <= value < _US_MAX:
        return "us"
    raise ArchiveError(f"open time unit not recognized: {value}")


def open_time_to_utc_date(open_time: int | float | str, unit: OpenTimeUnit) -> str:
    """Convert a Binance kline open time to UTC YYYY-MM-DD."""
    try:
        value = int(float(open_time))
    except (TypeError, ValueError) as exc:
        raise ArchiveError(f"non-numeric open time: {open_time!r}") from exc
    if unit == "ms":
        seconds = value / 1000.0
    elif unit == "us":
        seconds = value / 1_000_000.0
    else:
        raise ArchiveError(f"unsupported open time unit: {unit!r}")
    tm = time.gmtime(seconds)
    return f"{tm.tm_year:04d}-{tm.tm_mon:02d}-{tm.tm_mday:02d}"


def parse_monthly_kline_zip(zip_path: Path) -> KlineParseResult:
    """Read open_time values from the CSV inside a Binance monthly kline zip.

    Detects a single open-time unit for the file (ms or us). Mixed units raise.
    Callers decide whether the detected unit is acceptable.
    """
    dates: set[str] = set()
    detected: OpenTimeUnit | None = None
    with zipfile.ZipFile(zip_path) as zf:
        names = [n for n in zf.namelist() if n.endswith(".csv")]
        if not names:
            raise ArchiveError(f"no CSV inside {zip_path.name}")
        with zf.open(names[0]) as raw:
            text = io.TextIOWrapper(raw, encoding="utf-8", newline="")
            reader = csv.reader(text)
            for row in reader:
                if not row:
                    continue
                if row[0].strip().lower() in ("open_time", "open time"):
                    continue
                unit = detect_open_time_unit(row[0])
                if detected is None:
                    detected = unit
                elif unit != detected:
                    raise ArchiveError(
                        f"mixed open-time units in {zip_path.name}: {detected} and {unit}"
                    )
                dates.add(open_time_to_utc_date(row[0], unit))
    if detected is None:
        return KlineParseResult(dates=frozenset(), open_time_unit="ms")
    return KlineParseResult(dates=frozenset(dates), open_time_unit=detected)


def pairs_for_mapped_symbol_map(symbol_map_path: Path = _DEFAULT_SYMBOL_MAP) -> list[str]:
    """Return sorted unique {base}USDT / {base}BTC pairs for mapped map rows, plus BTCUSDT.

    Skips pairs whose quote equals the base (e.g. BTCBTC). Reads ``status`` /
    ``binance_base`` columns only (no full map validation).
    """
    pairs: set[str] = set()
    with symbol_map_path.open(encoding="utf-8", newline="") as fh:
        reader = csv.DictReader(fh)
        if not reader.fieldnames or "status" not in reader.fieldnames:
            raise ArchiveError(f"symbol map missing status column: {symbol_map_path}")
        if "binance_base" not in reader.fieldnames:
            raise ArchiveError(
                f"symbol map missing binance_base column: {symbol_map_path}"
            )
        for row in reader:
            if (row.get("status") or "").strip() != "mapped":
                continue
            base = (row.get("binance_base") or "").strip().upper()
            if not base:
                continue
            for quote in ("USDT", "BTC"):
                if base == quote:
                    continue
                pairs.add(f"{base}{quote}")
    pairs.add("BTCUSDT")
    return sorted(pairs)


def pairs_from_corporate_actions(
    corporate_actions_path: Path = _DEFAULT_CORPORATE_ACTIONS,
) -> list[str]:
    """Return kept_pair and spun_off_pair symbols from the corporate-actions file."""
    if not corporate_actions_path.is_file():
        return []
    pairs: set[str] = set()
    with corporate_actions_path.open(encoding="utf-8", newline="") as fh:
        reader = csv.DictReader(fh)
        if reader.fieldnames is None:
            raise ArchiveError(f"corporate actions file is empty: {corporate_actions_path}")
        required = {"kept_pair", "spun_off_pair"}
        if required - set(reader.fieldnames):
            raise ArchiveError(
                f"corporate actions missing columns {sorted(required)}: "
                f"{corporate_actions_path}"
            )
        for row in reader:
            kept = (row.get("kept_pair") or "").strip().upper()
            spun = (row.get("spun_off_pair") or "").strip().upper()
            if kept:
                pairs.add(kept)
            if spun:
                pairs.add(spun)
    return sorted(pairs)


def pairs_for_archive_operations(
    symbol_map_path: Path = _DEFAULT_SYMBOL_MAP,
    corporate_actions_path: Path = _DEFAULT_CORPORATE_ACTIONS,
) -> list[str]:
    """Pairs for download / verify-offline: mapped coverage pairs plus corporate-action pairs."""
    pairs = set(pairs_for_mapped_symbol_map(symbol_map_path))
    pairs.update(pairs_from_corporate_actions(corporate_actions_path))
    return sorted(pairs)


@dataclass
class DownloadSummary:
    pairs_listed: int
    files_downloaded: int
    files_already_cached: int
    pairs_with_no_data: list[str]


@dataclass
class VerifyOfflineSummary:
    pairs_checked: int
    files_verified: int
    pairs_with_no_data: list[str]


def download_month_range(
    *,
    from_month: str,
    to_month: str,
    cache_dir: Path,
    pairs: Iterable[str],
    fetch_bytes: FetchBytes | None = None,
    offline: bool = False,
) -> DownloadSummary:
    """List and download monthly zips for ``pairs`` in ``from_month``..``to_month``."""
    start = parse_month(from_month, label="from_month")
    end = parse_month(to_month, label="to_month")
    fetch = None if offline else (fetch_bytes or default_fetch_bytes)
    downloaded = 0
    cached = 0
    listed = 0
    no_data: list[str] = []
    for pair in pairs:
        keys = list_monthly_zip_keys(
            pair,
            from_month=start,
            to_month=end,
            cache_dir=cache_dir,
            fetch_bytes=fetch,
            offline=offline,
        )
        listed += 1
        if not keys:
            no_data.append(pair)
            continue
        for key in keys:
            _path, status = download_zip_with_status(
                key,
                cache_dir,
                fetch_bytes=fetch,
                offline=offline,
            )
            if status == "cached":
                cached += 1
            else:
                downloaded += 1
    return DownloadSummary(
        pairs_listed=listed,
        files_downloaded=downloaded,
        files_already_cached=cached,
        pairs_with_no_data=no_data,
    )


def verify_offline_month_range(
    *,
    from_month: str,
    to_month: str,
    cache_dir: Path,
    pairs: Iterable[str],
) -> VerifyOfflineSummary:
    """Offline-only: confirm listings, zips and local checksums for the range."""
    start = parse_month(from_month, label="from_month")
    end = parse_month(to_month, label="to_month")
    checked = 0
    verified = 0
    no_data: list[str] = []
    for pair in pairs:
        keys = list_monthly_zip_keys(
            pair,
            from_month=start,
            to_month=end,
            cache_dir=cache_dir,
            offline=True,
        )
        checked += 1
        if not keys:
            no_data.append(pair)
            continue
        for key in keys:
            download_zip_with_status(key, cache_dir, offline=True)
            verified += 1
    return VerifyOfflineSummary(
        pairs_checked=checked,
        files_verified=verified,
        pairs_with_no_data=no_data,
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m lab.research.binance_archive",
        description="Binance Vision public-archive list/download helpers.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    dl = sub.add_parser(
        "download",
        help="Download monthly 1d kline zips for coverage-mapped pairs.",
    )
    dl.add_argument("--from", dest="from_month", required=True, help="YYYY-MM inclusive")
    dl.add_argument("--to", dest="to_month", required=True, help="YYYY-MM inclusive")
    dl.add_argument("--cache-dir", type=Path, default=_DEFAULT_CACHE)
    dl.add_argument(
        "--symbol-map",
        type=Path,
        default=_DEFAULT_SYMBOL_MAP,
        help="Symbol map CSV (mapped rows define pairs)",
    )
    dl.add_argument(
        "--corporate-actions",
        type=Path,
        default=_DEFAULT_CORPORATE_ACTIONS,
        help="Corporate actions CSV (kept/spun-off pairs are also downloaded)",
    )

    vo = sub.add_parser(
        "verify-offline",
        help="Verify cached zips/checksums/listings with no network access.",
    )
    vo.add_argument("--from", dest="from_month", required=True, help="YYYY-MM inclusive")
    vo.add_argument("--to", dest="to_month", required=True, help="YYYY-MM inclusive")
    vo.add_argument("--cache-dir", type=Path, default=_DEFAULT_CACHE)
    vo.add_argument(
        "--symbol-map",
        type=Path,
        default=_DEFAULT_SYMBOL_MAP,
        help="Symbol map CSV (mapped rows define pairs)",
    )
    vo.add_argument(
        "--corporate-actions",
        type=Path,
        default=_DEFAULT_CORPORATE_ACTIONS,
        help="Corporate actions CSV (kept/spun-off pairs are also verified)",
    )

    args = parser.parse_args(argv)

    try:
        pairs = pairs_for_archive_operations(
            args.symbol_map, args.corporate_actions
        )
        if args.command == "download":
            summary = download_month_range(
                from_month=args.from_month,
                to_month=args.to_month,
                cache_dir=args.cache_dir,
                pairs=pairs,
                fetch_bytes=default_fetch_bytes,
                offline=False,
            )
            print(f"pairs listed: {summary.pairs_listed}")
            print(f"files downloaded: {summary.files_downloaded}")
            print(f"files already cached: {summary.files_already_cached}")
            print(
                "pairs with no data in the range: "
                + (
                    ", ".join(summary.pairs_with_no_data)
                    if summary.pairs_with_no_data
                    else "(none)"
                )
            )
            return 0
        if args.command == "verify-offline":
            summary = verify_offline_month_range(
                from_month=args.from_month,
                to_month=args.to_month,
                cache_dir=args.cache_dir,
                pairs=pairs,
            )
            print(f"pairs checked: {summary.pairs_checked}")
            print(f"files verified: {summary.files_verified}")
            print(
                "pairs with no data in the range: "
                + (
                    ", ".join(summary.pairs_with_no_data)
                    if summary.pairs_with_no_data
                    else "(none)"
                )
            )
            return 0
    except (ArchiveError, ValueError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    parser.error(f"unknown command {args.command!r}")
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
