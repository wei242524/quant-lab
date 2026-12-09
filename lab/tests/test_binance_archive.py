"""Tests for lab.research.binance_archive (no network)."""

from __future__ import annotations

import hashlib
import io
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from urllib.error import URLError

import pytest

from lab.research import binance_archive as ba
from lab.research import binance_coverage as bc


def _ms(year: int, month: int, day: int) -> int:
    return int(datetime(year, month, day, tzinfo=timezone.utc).timestamp() * 1000)


def _us(year: int, month: int, day: int) -> int:
    return _ms(year, month, day) * 1000


def _s3_xml(
    keys: list[str], *, truncated: bool = False, next_marker: str | None = None
) -> str:
    parts = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        '<ListBucketResult xmlns="http://s3.amazonaws.com/doc/2006-03-01/">',
    ]
    for key in keys:
        parts.append(f"<Contents><Key>{key}</Key></Contents>")
    parts.append(f"<IsTruncated>{str(truncated).lower()}</IsTruncated>")
    if next_marker:
        parts.append(f"<NextMarker>{next_marker}</NextMarker>")
    parts.append("</ListBucketResult>")
    return "".join(parts)


def _zip_bytes(open_times: list[int]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        lines = [f"{ot},1,1,1,1,1,{ot}\n" for ot in open_times]
        zf.writestr("klines.csv", "".join(lines))
    return buf.getvalue()


def _tiny_map(path: Path) -> Path:
    path.write_text(
        "cmc_rank,cmc_symbol,coin_name,binance_base,valid_from,valid_to,status,note\n"
        "1,BTC,Bitcoin,BTC,,,mapped,ok\n",
        encoding="utf-8",
    )
    return path


def test_month_range_filtering_only_inside_from_to() -> None:
    keys = [
        "data/spot/monthly/klines/BTCUSDT/1d/BTCUSDT-1d-2017-09.zip",
        "data/spot/monthly/klines/BTCUSDT/1d/BTCUSDT-1d-2017-10.zip",
        "data/spot/monthly/klines/BTCUSDT/1d/BTCUSDT-1d-2017-11.zip",
        "data/spot/monthly/klines/BTCUSDT/1d/BTCUSDT-1d-2017-12.zip",
        "data/spot/monthly/klines/BTCUSDT/1d/BTCUSDT-1d-2018-01.zip",
    ]
    kept = ba.filter_keys_to_month_range(keys, "2017-10", "2017-12")
    assert kept == [
        "data/spot/monthly/klines/BTCUSDT/1d/BTCUSDT-1d-2017-10.zip",
        "data/spot/monthly/klines/BTCUSDT/1d/BTCUSDT-1d-2017-11.zip",
        "data/spot/monthly/klines/BTCUSDT/1d/BTCUSDT-1d-2017-12.zip",
    ]


def test_list_monthly_zip_keys_respects_month_range() -> None:
    all_keys = [
        "data/spot/monthly/klines/ETHUSDT/1d/ETHUSDT-1d-2017-09.zip",
        "data/spot/monthly/klines/ETHUSDT/1d/ETHUSDT-1d-2017-10.zip",
        "data/spot/monthly/klines/ETHUSDT/1d/ETHUSDT-1d-2017-12.zip",
        "data/spot/monthly/klines/ETHUSDT/1d/ETHUSDT-1d-2018-01.zip",
    ]

    def fetch(url: str) -> bytes:  # noqa: ARG001
        return _s3_xml(all_keys).encode()

    listed = ba.list_monthly_zip_keys(
        "ETHUSDT", from_month="2017-10", to_month="2017-12", fetch_bytes=fetch
    )
    assert listed == [
        "data/spot/monthly/klines/ETHUSDT/1d/ETHUSDT-1d-2017-10.zip",
        "data/spot/monthly/klines/ETHUSDT/1d/ETHUSDT-1d-2017-12.zip",
    ]


def test_download_month_range_skips_outside_months(tmp_path: Path) -> None:
    key_in = "data/spot/monthly/klines/BTCUSDT/1d/BTCUSDT-1d-2017-11.zip"
    key_out = "data/spot/monthly/klines/BTCUSDT/1d/BTCUSDT-1d-2018-01.zip"
    payload = _zip_bytes([_ms(2017, 11, 1)])
    digest = hashlib.sha256(payload).hexdigest()
    downloaded_urls: list[str] = []

    def fetch(url: str) -> bytes:
        if "delimiter=" in url or "prefix=" in url:
            return _s3_xml([key_in, key_out]).encode()
        if url.endswith(".CHECKSUM"):
            zip_name = url.rsplit("/", 1)[-1].removesuffix(".CHECKSUM")
            return f"{digest}  {zip_name}\n".encode()
        downloaded_urls.append(url)
        return payload

    summary = ba.download_month_range(
        from_month="2017-10",
        to_month="2017-12",
        cache_dir=tmp_path,
        pairs=["BTCUSDT"],
        fetch_bytes=fetch,
    )
    assert summary.files_downloaded == 1
    assert summary.files_already_cached == 0
    assert summary.pairs_with_no_data == []
    assert all("2018-01" not in u for u in downloaded_urls)
    assert (tmp_path / "BTCUSDT-1d-2017-11.zip").is_file()
    assert (tmp_path / "BTCUSDT-1d-2017-11.zip.CHECKSUM").is_file()
    listing = ba.load_pair_listing(tmp_path, "BTCUSDT")
    assert key_in in listing.keys
    assert key_out in listing.keys


def test_detect_open_time_unit_ms_and_us() -> None:
    assert ba.detect_open_time_unit(_ms(2018, 6, 1)) == "ms"
    assert ba.detect_open_time_unit(_us(2018, 6, 1)) == "us"


def test_parse_monthly_kline_zip_detects_ms_and_us(tmp_path: Path) -> None:
    ms_path = tmp_path / "ms.zip"
    ms_path.write_bytes(_zip_bytes([_ms(2018, 1, 1), _ms(2018, 1, 2)]))
    ms_parsed = ba.parse_monthly_kline_zip(ms_path)
    assert ms_parsed.open_time_unit == "ms"
    assert "2018-01-01" in ms_parsed.dates
    assert "2018-01-02" in ms_parsed.dates

    us_path = tmp_path / "us.zip"
    us_path.write_bytes(_zip_bytes([_us(2018, 1, 1)]))
    us_parsed = ba.parse_monthly_kline_zip(us_path)
    assert us_parsed.open_time_unit == "us"
    assert "2018-01-01" in us_parsed.dates


def test_coverage_voids_on_us_in_window(tmp_path: Path) -> None:
    path = tmp_path / "us.zip"
    path.write_bytes(_zip_bytes([_us(2018, 1, 1)]))
    with pytest.raises(bc.CoverageVoid, match="milliseconds"):
        bc.dates_from_monthly_zip(path)


def test_download_cli_network_error_exit_2(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(ba.time, "sleep", lambda _s: None)

    def boom(url: str) -> bytes:  # noqa: ARG001
        raise ba.ArchiveError("network failure after retries for x")

    monkeypatch.setattr(ba, "default_fetch_bytes", boom)
    map_path = _tiny_map(tmp_path / "map.csv")
    code = ba.main(
        [
            "download",
            "--from",
            "2017-10",
            "--to",
            "2017-12",
            "--cache-dir",
            str(tmp_path / "cache"),
            "--symbol-map",
            str(map_path),
        ]
    )
    assert code == 2


def test_download_cli_checksum_mismatch_exit_2(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    key = "data/spot/monthly/klines/BTCUSDT/1d/BTCUSDT-1d-2017-10.zip"

    def fetch(url: str) -> bytes:
        if "delimiter=" in url or "prefix=" in url:
            return _s3_xml([key]).encode()
        if url.endswith(".CHECKSUM"):
            return f"{'a' * 64}  BTCUSDT-1d-2017-10.zip\n".encode()
        return b"wrong-bytes"

    monkeypatch.setattr(ba, "default_fetch_bytes", fetch)
    # Narrow pairs so BTCBTC empty listing is not required.
    monkeypatch.setattr(
        ba, "pairs_for_archive_operations", lambda *_a, **_k: ["BTCUSDT"]
    )
    map_path = _tiny_map(tmp_path / "map.csv")
    code = ba.main(
        [
            "download",
            "--from",
            "2017-10",
            "--to",
            "2017-12",
            "--cache-dir",
            str(tmp_path / "cache"),
            "--symbol-map",
            str(map_path),
        ]
    )
    assert code == 2


def test_download_cli_network_error_via_urlopen_exit_2(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def counting_urlopen(req, timeout=60):  # noqa: ANN001, ARG001
        raise URLError("simulated down")

    monkeypatch.setattr(ba, "urlopen", counting_urlopen)
    monkeypatch.setattr(ba.time, "sleep", lambda _s: None)
    monkeypatch.setattr(
        ba, "pairs_for_archive_operations", lambda *_a, **_k: ["BTCUSDT"]
    )
    map_path = _tiny_map(tmp_path / "map.csv")
    code = ba.main(
        [
            "download",
            "--from",
            "2017-10",
            "--to",
            "2017-12",
            "--cache-dir",
            str(tmp_path / "cache"),
            "--symbol-map",
            str(map_path),
        ]
    )
    assert code == 2


def _seed_cache(
    cache_dir: Path,
    *,
    pair: str,
    key: str,
    payload: bytes,
    checksum_text: str | None = None,
    listing_keys: list[str] | None = None,
    write_checksum: bool = True,
) -> None:
    cache_dir.mkdir(parents=True, exist_ok=True)
    zip_name = Path(key).name
    zip_path = cache_dir / zip_name
    zip_path.write_bytes(payload)
    if write_checksum:
        text = checksum_text or f"{hashlib.sha256(payload).hexdigest()}  {zip_name}\n"
        ba.checksum_path_for_zip(zip_path).write_text(text, encoding="utf-8")
    ba.save_pair_listing(
        cache_dir,
        pair,
        listing_keys if listing_keys is not None else [key],
        fetched_at_utc="2020-01-01T00:00:00Z",
    )


def test_offline_mode_makes_zero_fetch_calls(tmp_path: Path) -> None:
    key = "data/spot/monthly/klines/BTCUSDT/1d/BTCUSDT-1d-2017-11.zip"
    payload = _zip_bytes([_ms(2017, 11, 1)])
    _seed_cache(tmp_path, pair="BTCUSDT", key=key, payload=payload)

    def boom(url: str) -> bytes:  # noqa: ARG001
        raise AssertionError(f"fetch_bytes called in offline mode: {url}")

    keys = ba.list_monthly_zip_keys(
        "BTCUSDT",
        from_month="2017-10",
        to_month="2017-12",
        cache_dir=tmp_path,
        fetch_bytes=boom,
        offline=True,
    )
    assert keys == [key]
    path, status = ba.download_zip_with_status(
        key, tmp_path, fetch_bytes=boom, offline=True
    )
    assert status == "cached"
    assert path.is_file()
    summary = ba.verify_offline_month_range(
        from_month="2017-10",
        to_month="2017-12",
        cache_dir=tmp_path,
        pairs=["BTCUSDT"],
    )
    assert summary.files_verified == 1


def test_offline_missing_listing_errors(tmp_path: Path) -> None:
    with pytest.raises(ba.ArchiveError, match="missing listing"):
        ba.list_monthly_zip_keys(
            "BTCUSDT",
            from_month="2017-10",
            to_month="2017-12",
            cache_dir=tmp_path,
            offline=True,
        )


def test_offline_listed_month_missing_zip_errors(tmp_path: Path) -> None:
    key = "data/spot/monthly/klines/BTCUSDT/1d/BTCUSDT-1d-2017-11.zip"
    ba.save_pair_listing(
        tmp_path, "BTCUSDT", [key], fetched_at_utc="2020-01-01T00:00:00Z"
    )
    with pytest.raises(ba.ArchiveError, match="missing zip"):
        ba.download_zip_with_status(key, tmp_path, offline=True)


def test_offline_missing_local_checksum_errors(tmp_path: Path) -> None:
    key = "data/spot/monthly/klines/BTCUSDT/1d/BTCUSDT-1d-2017-11.zip"
    payload = _zip_bytes([_ms(2017, 11, 1)])
    _seed_cache(
        tmp_path, pair="BTCUSDT", key=key, payload=payload, write_checksum=False
    )
    with pytest.raises(ba.ArchiveError, match="missing local checksum"):
        ba.download_zip_with_status(key, tmp_path, offline=True)


def test_offline_checksum_mismatch_errors(tmp_path: Path) -> None:
    key = "data/spot/monthly/klines/BTCUSDT/1d/BTCUSDT-1d-2017-11.zip"
    payload = _zip_bytes([_ms(2017, 11, 1)])
    _seed_cache(
        tmp_path,
        pair="BTCUSDT",
        key=key,
        payload=payload,
        checksum_text=f"{'a' * 64}  BTCUSDT-1d-2017-11.zip\n",
    )
    with pytest.raises(ba.ArchiveError, match="checksum mismatch"):
        ba.download_zip_with_status(key, tmp_path, offline=True)


def test_online_cached_zip_with_local_checksum_no_network(tmp_path: Path) -> None:
    key = "data/spot/monthly/klines/BTCUSDT/1d/BTCUSDT-1d-2017-11.zip"
    payload = _zip_bytes([_ms(2017, 11, 1)])
    _seed_cache(tmp_path, pair="BTCUSDT", key=key, payload=payload)

    def boom(url: str) -> bytes:  # noqa: ARG001
        raise AssertionError(f"unexpected network call: {url}")

    path, status = ba.download_zip_with_status(key, tmp_path, fetch_bytes=boom)
    assert status == "cached"
    assert path.name == "BTCUSDT-1d-2017-11.zip"


def test_online_cached_zip_without_checksum_fetches_once(tmp_path: Path) -> None:
    key = "data/spot/monthly/klines/BTCUSDT/1d/BTCUSDT-1d-2017-11.zip"
    payload = _zip_bytes([_ms(2017, 11, 1)])
    digest = hashlib.sha256(payload).hexdigest()
    zip_path = tmp_path / "BTCUSDT-1d-2017-11.zip"
    tmp_path.mkdir(parents=True, exist_ok=True)
    zip_path.write_bytes(payload)
    calls: list[str] = []

    def fetch(url: str) -> bytes:
        calls.append(url)
        if url.endswith(".CHECKSUM"):
            return f"{digest}  BTCUSDT-1d-2017-11.zip\n".encode()
        raise AssertionError(f"unexpected fetch: {url}")

    path, status = ba.download_zip_with_status(key, tmp_path, fetch_bytes=fetch)
    assert status == "cached"
    assert path == zip_path
    assert len(calls) == 1
    assert calls[0].endswith(".CHECKSUM")
    checksum_path = ba.checksum_path_for_zip(zip_path)
    assert checksum_path.is_file()
    assert digest in checksum_path.read_text(encoding="utf-8")


def test_listing_file_stores_all_keys_and_empty(tmp_path: Path) -> None:
    keys = [
        "data/spot/monthly/klines/ETHUSDT/1d/ETHUSDT-1d-2017-09.zip",
        "data/spot/monthly/klines/ETHUSDT/1d/ETHUSDT-1d-2017-11.zip",
        "data/spot/monthly/klines/ETHUSDT/1d/ETHUSDT-1d-2018-01.zip",
    ]

    def fetch(url: str) -> bytes:  # noqa: ARG001
        return _s3_xml(keys).encode()

    filtered = ba.list_monthly_zip_keys(
        "ETHUSDT",
        from_month="2017-10",
        to_month="2017-12",
        cache_dir=tmp_path,
        fetch_bytes=fetch,
    )
    assert filtered == [
        "data/spot/monthly/klines/ETHUSDT/1d/ETHUSDT-1d-2017-11.zip",
    ]
    listing = ba.load_pair_listing(tmp_path, "ETHUSDT")
    assert list(listing.keys) == sorted(keys)
    assert listing.fetched_at_utc.endswith("Z")

    def fetch_empty(url: str) -> bytes:  # noqa: ARG001
        return _s3_xml([]).encode()

    empty = ba.list_monthly_zip_keys(
        "ZZZUSDT",
        from_month="2017-10",
        to_month="2017-12",
        cache_dir=tmp_path,
        fetch_bytes=fetch_empty,
    )
    assert empty == []
    empty_listing = ba.load_pair_listing(tmp_path, "ZZZUSDT")
    assert list(empty_listing.keys) == []
    assert empty_listing.fetched_at_utc


def test_btctbtc_never_generated(tmp_path: Path) -> None:
    map_path = _tiny_map(tmp_path / "map.csv")
    pairs = ba.pairs_for_mapped_symbol_map(map_path)
    assert "BTCUSDT" in pairs
    assert "BTCBTC" not in pairs
    real_map = ba._DEFAULT_SYMBOL_MAP
    real_pairs = ba.pairs_for_mapped_symbol_map(real_map)
    assert "BTCBTC" not in real_pairs
    assert "USDTUSDT" not in real_pairs


def test_corporate_action_pairs_in_archive_ops_not_coverage(tmp_path: Path) -> None:
    actions = tmp_path / "actions.csv"
    actions.write_text(
        "cmc_symbol,kind,last_pre_date,reference_date,kept_pair,spun_off_pair,note\n"
        "BCH,spin_off,2018-11-15,2018-11-17,BCHABCUSDT,BCHSVUSDT,note\n",
        encoding="utf-8",
    )
    map_path = _tiny_map(tmp_path / "map.csv")
    archive_pairs = ba.pairs_for_archive_operations(map_path, actions)
    assert "BCHABCUSDT" in archive_pairs
    assert "BCHSVUSDT" in archive_pairs

    # Coverage pair generation stays on mapped bases only (no BCHSV).
    from lab.research import binance_coverage as bc

    rows = bc.load_symbol_map(bc._DEFAULT_SYMBOL_MAP)
    coverage_pairs: set[str] = set()
    for row in rows:
        if row.status != "mapped" or not row.binance_base:
            continue
        base = row.binance_base.strip().upper()
        for quote in bc._QUOTES:
            coverage_pairs.add(f"{base}{quote}")
    assert "BCHSVUSDT" not in coverage_pairs
    assert "BCHABCUSDT" in coverage_pairs  # mapped BCHABC base


def test_verify_offline_cli_exit_codes(tmp_path: Path) -> None:
    map_path = _tiny_map(tmp_path / "map.csv")
    cache = tmp_path / "cache"
    empty_actions = tmp_path / "actions.csv"
    empty_actions.write_text(
        "cmc_symbol,kind,last_pre_date,reference_date,kept_pair,spun_off_pair,note\n",
        encoding="utf-8",
    )
    code_missing = ba.main(
        [
            "verify-offline",
            "--from",
            "2017-10",
            "--to",
            "2017-12",
            "--cache-dir",
            str(cache),
            "--symbol-map",
            str(map_path),
            "--corporate-actions",
            str(empty_actions),
        ]
    )
    assert code_missing == 2

    key = "data/spot/monthly/klines/BTCUSDT/1d/BTCUSDT-1d-2017-11.zip"
    payload = _zip_bytes([_ms(2017, 11, 1)])
    _seed_cache(cache, pair="BTCUSDT", key=key, payload=payload)
    # Map also implies no other pairs after BTCBTC skip: only BTCUSDT.
    # Empty listing for any extra pair would fail; ensure only BTCUSDT is checked.
    code_ok = ba.main(
        [
            "verify-offline",
            "--from",
            "2017-10",
            "--to",
            "2017-12",
            "--cache-dir",
            str(cache),
            "--symbol-map",
            str(map_path),
            "--corporate-actions",
            str(empty_actions),
        ]
    )
    assert code_ok == 0
