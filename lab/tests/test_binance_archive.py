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
    monkeypatch.setattr(ba, "pairs_for_mapped_symbol_map", lambda _p: ["BTCUSDT"])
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
    monkeypatch.setattr(ba, "pairs_for_mapped_symbol_map", lambda _p: ["BTCUSDT"])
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
