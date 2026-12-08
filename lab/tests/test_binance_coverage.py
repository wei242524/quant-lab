"""Tests for lab.research.binance_coverage (no network)."""

from __future__ import annotations

import importlib.util
import io
import sys
import zipfile
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from urllib.error import URLError

import pytest

_MODULE_PATH = (
    Path(__file__).resolve().parents[2] / "lab" / "research" / "binance_coverage.py"
)
_SPEC = importlib.util.spec_from_file_location("binance_coverage", _MODULE_PATH)
assert _SPEC is not None and _SPEC.loader is not None
bc = importlib.util.module_from_spec(_SPEC)
sys.modules["binance_coverage"] = bc
_SPEC.loader.exec_module(bc)


def _ms(year: int, month: int, day: int) -> int:
    return int(datetime(year, month, day, tzinfo=timezone.utc).timestamp() * 1000)


def _zip_with_days(path: Path, days: list[tuple[int, int, int]]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        lines = ["open_time,open,high,low,close,volume,close_time"]
        for y, m, d in days:
            ot = _ms(y, m, d)
            lines.append(f"{ot},1,1,1,1,1,{ot + 86400000 - 1}")
        zf.writestr("klines.csv", "\n".join(lines) + "\n")
    path.write_bytes(buf.getvalue())
    return path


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


def test_load_b_list_is_okx_no_data() -> None:
    b = bc.load_b_list(bc._DEFAULT_OKX_COVERAGE)
    assert len(b) == 17
    assert "BTC" not in b and "ETH" not in b
    assert "MIOTA" in b and "BCC" in b


def test_parse_s3_list_xml_and_pagination() -> None:
    page1 = _s3_xml(
        ["data/spot/monthly/klines/BTCUSDT/1d/BTCUSDT-1d-2018-01.zip"],
        truncated=True,
        next_marker="data/spot/monthly/klines/BTCUSDT/1d/BTCUSDT-1d-2018-01.zip",
    )
    keys, truncated, marker = bc.parse_s3_list_xml(page1)
    assert truncated is True
    assert marker is not None and marker.endswith("2018-01.zip")
    assert keys[0].endswith(".zip")

    calls: list[str] = []

    def fetch(url: str) -> bytes:
        calls.append(url)
        if "marker=" not in url:
            return page1.encode()
        return _s3_xml(
            ["data/spot/monthly/klines/BTCUSDT/1d/BTCUSDT-1d-2018-02.zip"],
            truncated=False,
        ).encode()

    listed = bc.list_monthly_zip_keys("BTCUSDT", fetch_bytes=fetch)
    assert len(calls) == 2
    assert any("marker=" in u for u in calls)
    assert listed == [
        "data/spot/monthly/klines/BTCUSDT/1d/BTCUSDT-1d-2018-01.zip",
        "data/spot/monthly/klines/BTCUSDT/1d/BTCUSDT-1d-2018-02.zip",
    ]


def test_empty_listing_means_no_data_for_pair() -> None:
    assert bc.list_monthly_zip_keys("ZZZUSDT", fetch_bytes=lambda url: _s3_xml([]).encode()) == []


def test_checksum_mismatch_void(tmp_path: Path) -> None:
    key = "data/spot/monthly/klines/BTCUSDT/1d/BTCUSDT-1d-2018-01.zip"

    def fetch(url: str) -> bytes:
        if url.endswith(".CHECKSUM"):
            return f"{'a' * 64}  BTCUSDT-1d-2018-01.zip\n".encode()
        return b"not-the-right-bytes"

    with pytest.raises(bc.CoverageVoid, match="checksum"):
        bc.download_zip_verified(key, tmp_path, fetch_bytes=fetch)


def test_network_error_after_retries_void(monkeypatch: pytest.MonkeyPatch) -> None:
    count = {"n": 0}

    def counting_urlopen(req, timeout=60):  # noqa: ANN001, ARG001
        count["n"] += 1
        raise URLError("simulated down")

    monkeypatch.setattr(bc, "urlopen", counting_urlopen)
    monkeypatch.setattr(bc.time, "sleep", lambda _s: None)
    with pytest.raises(bc.CoverageVoid, match="network failure"):
        bc.default_fetch_bytes("https://example.invalid/y")
    assert count["n"] == bc._MAX_RETRIES


def test_start_and_gap_rules() -> None:
    late = {f"2018-02-{d:02d}" for d in range(1, 28)}
    covered, first, *_rest = bc.evaluate_dates(late)
    assert first == "2018-02-01"
    assert covered is False

    start = date(2018, 1, 1)
    days8 = [(start + timedelta(days=i)).isoformat() for i in range(10)]
    after8 = start + timedelta(days=10 + 8)
    days8 += [(after8 + timedelta(days=i)).isoformat() for i in range(40)]
    covered8, _, _, gap8, _ = bc.evaluate_dates(set(days8))
    assert gap8 == 8
    assert covered8 is False

    days7 = [(start + timedelta(days=i)).isoformat() for i in range(10)]
    after7 = start + timedelta(days=10 + 7)
    days7 += [(after7 + timedelta(days=i)).isoformat() for i in range(40)]
    covered7, _, _, gap7, _ = bc.evaluate_dates(set(days7))
    assert gap7 == 7
    assert covered7 is True


def test_usdt_gap_filled_by_btc(tmp_path: Path) -> None:
    start = date(2018, 1, 1)
    usdt_days = [start + timedelta(days=i) for i in range(0, 10)]
    btc_fill = [start + timedelta(days=i) for i in range(10, 18)]
    usdt_cont = [start + timedelta(days=i) for i in range(18, 60)]

    z_usdt = _zip_with_days(
        tmp_path / "U.zip",
        [(d.year, d.month, d.day) for d in usdt_days + usdt_cont],
    )
    z_btc = _zip_with_days(
        tmp_path / "B.zip",
        [(d.year, d.month, d.day) for d in btc_fill],
    )

    def list_keys(pair: str) -> list[str]:
        if pair == "AAAUSDT":
            return ["AAAUSDT.zip"]
        if pair == "AAABTC":
            return ["AAABTC.zip"]
        return []

    def download(key: str, cache_dir: Path) -> Path:  # noqa: ARG001
        return z_usdt if "USDT" in key else z_btc

    rows = [
        bc.SymbolMapRow(99, "AAA", "Asset A", "AAA", "2018-01-01", "", "mapped", "")
    ]
    dates, pairs = bc.collect_coin_dates(
        rows, cache_dir=tmp_path / "cache", list_keys=list_keys, download_zip=download
    )
    covered, _, _, gap, _ = bc.evaluate_dates(dates)
    assert set(pairs) == {"AAAUSDT", "AAABTC"}
    assert gap == 0
    assert covered is True


def test_two_binance_symbols_union(tmp_path: Path) -> None:
    jan = [(2018, 1, d) for d in range(1, 32)]
    feb = [(2018, 2, d) for d in range(1, 29)]
    z_old = _zip_with_days(tmp_path / "old.zip", jan)
    z_new = _zip_with_days(tmp_path / "new.zip", feb)

    def list_keys(pair: str) -> list[str]:
        if pair.startswith("OLD") and pair.endswith("USDT"):
            return ["OLD.zip"]
        if pair.startswith("NEW") and pair.endswith("USDT"):
            return ["NEW.zip"]
        return []

    def download(key: str, cache_dir: Path) -> Path:  # noqa: ARG001
        return z_old if key.startswith("OLD") else z_new

    rows = [
        bc.SymbolMapRow(1, "COIN", "Coin", "OLD", "2018-01-01", "2018-01-31", "mapped", ""),
        bc.SymbolMapRow(1, "COIN", "Coin", "NEW", "2018-02-01", "", "mapped", ""),
    ]
    dates, pairs = bc.collect_coin_dates(
        rows, cache_dir=tmp_path / "c", list_keys=list_keys, download_zip=download
    )
    assert "OLDUSDT" in pairs and "NEWUSDT" in pairs
    assert min(dates) == "2018-01-01"
    assert "2018-02-15" in dates
    covered, *_ = bc.evaluate_dates(dates)
    assert covered is True


def test_early_end_covered_ended_early_true() -> None:
    start = date(2018, 1, 1)
    days = {(start + timedelta(days=i)).isoformat() for i in range(0, 400)}
    covered, _first, last, _gap, ended_early = bc.evaluate_dates(days)
    assert covered is True
    assert ended_early is True
    assert last < bc.WINDOW_END


def test_btc_control_not_covered_void_verdict() -> None:
    results = [
        bc.CoinResult("BTC", "Bitcoin", covered=False, in_b_list=False),
        bc.CoinResult("ETH", "Ethereum", covered=True, in_b_list=False),
    ]
    for i in range(27):
        results.append(bc.CoinResult(f"X{i}", "x", covered=True, in_b_list=i < 12))
    assert bc.verdict_for(results)[0] == "VOID"


def test_microsecond_timestamps_void(tmp_path: Path) -> None:
    path = tmp_path / "us.zip"
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        us = _ms(2018, 1, 1) * 1000
        zf.writestr("k.csv", f"{us},1,1,1,1,1,0\n")
    path.write_bytes(buf.getvalue())
    with pytest.raises(bc.CoverageVoid, match="milliseconds"):
        bc.dates_from_monthly_zip(path)


def test_uncertain_and_not_on_binance_not_covered(tmp_path: Path) -> None:
    r1 = bc.assess_coin(
        "BCC",
        "BitConnect",
        [bc.SymbolMapRow(20, "BCC", "BitConnect", "", "", "", "not_on_binance", "x")],
        in_b_list=True,
        cache_dir=tmp_path,
    )
    assert r1.covered is False
    assert r1.status == "not_on_binance"

    r2 = bc.assess_coin(
        "PPT",
        "Populous",
        [
            bc.SymbolMapRow(
                26, "PPT", "Populous", "PPT", "2018-01-01", "", "uncertain", "x"
            )
        ],
        in_b_list=True,
        cache_dir=tmp_path,
    )
    assert r2.covered is False
    assert r2.status == "uncertain"


def _make_results(covered_a: int, covered_b: int) -> list[bc.CoinResult]:
    results: list[bc.CoinResult] = [
        bc.CoinResult("BTC", "Bitcoin", covered=True, in_b_list=False),
        bc.CoinResult("ETH", "Ethereum", covered=True, in_b_list=False),
    ]
    b_needed = covered_b
    a_needed = covered_a - 2
    for i in range(27):
        in_b = i < 17
        if in_b:
            cov = b_needed > 0
            if cov:
                b_needed -= 1
                a_needed -= 1
        else:
            cov = a_needed > 0
            if cov:
                a_needed -= 1
        results.append(bc.CoinResult(f"C{i}", "c", covered=cov, in_b_list=in_b))
    return results


def test_verdict_thresholds_pass_and_fail() -> None:
    pass_rows = _make_results(20, 12)
    v, ca, ta, cb, tb = bc.verdict_for(pass_rows)
    assert (ca, ta, cb, tb) == (20, 29, 12, 17)
    assert v == "PASS"
    assert bc.verdict_for(_make_results(19, 12))[0] == "FAIL"
    assert bc.verdict_for(_make_results(20, 11))[0] == "FAIL"


def _write_valid_map(path: Path) -> Path:
    """Minimal valid map covering all 29 CMC non-stablecoins."""
    universe = bc.load_universe(bc._DEFAULT_UNIVERSE)
    lines = [",".join(bc._MAP_HEADER)]
    for sym, name, rank in universe:
        # Escape names that may contain commas (none in this CMC file).
        lines.append(f"{rank},{sym},{name},{sym},,,mapped,ok")
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def _check_map_exit(tmp_path: Path, map_text: str) -> int:
    map_path = tmp_path / "map.csv"
    map_path.write_text(map_text, encoding="utf-8")
    return bc.main(
        ["--check-map", "--symbol-map", str(map_path), "--universe", str(bc._DEFAULT_UNIVERSE)]
    )


def test_map_wrong_column_count_exit_2(tmp_path: Path) -> None:
    base = _write_valid_map(tmp_path / "ok.csv").read_text(encoding="utf-8")
    # Drop the note field on the BTC row -> 7 columns.
    lines = base.splitlines()
    lines[1] = "1,BTC,Bitcoin,BTC,,,mapped"  # missing note
    assert _check_map_exit(tmp_path, "\n".join(lines) + "\n") == 2


def test_map_invalid_status_exit_2(tmp_path: Path) -> None:
    base = _write_valid_map(tmp_path / "ok.csv").read_text(encoding="utf-8")
    lines = base.splitlines()
    lines[1] = "1,BTC,Bitcoin,BTC,,,bogus,ok"
    assert _check_map_exit(tmp_path, "\n".join(lines) + "\n") == 2


def test_map_binance_base_rules_exit_2(tmp_path: Path) -> None:
    base = _write_valid_map(tmp_path / "ok.csv").read_text(encoding="utf-8")
    lines = base.splitlines()
    # mapped with empty base
    lines[1] = "1,BTC,Bitcoin,,,,mapped,ok"
    assert _check_map_exit(tmp_path, "\n".join(lines) + "\n") == 2
    # not_on_binance with non-empty base
    lines[1] = "1,BTC,Bitcoin,BTC,,,not_on_binance,ok"
    assert _check_map_exit(tmp_path, "\n".join(lines) + "\n") == 2


def test_map_date_rules_exit_2(tmp_path: Path) -> None:
    base = _write_valid_map(tmp_path / "ok.csv").read_text(encoding="utf-8")
    lines = base.splitlines()
    lines[1] = "1,BTC,Bitcoin,BTC,2018-13-40,,mapped,ok"
    assert _check_map_exit(tmp_path, "\n".join(lines) + "\n") == 2
    lines[1] = "1,BTC,Bitcoin,BTC,2019-01-01,2018-01-01,mapped,ok"
    assert _check_map_exit(tmp_path, "\n".join(lines) + "\n") == 2


def test_map_universe_coverage_and_unknown_rank_exit_2(tmp_path: Path) -> None:
    base = _write_valid_map(tmp_path / "ok.csv").read_text(encoding="utf-8")
    lines = base.splitlines()
    # Drop WAVES (last data row) -> missing coin
    assert lines[-1].startswith("30,WAVES")
    missing = "\n".join(lines[:-1]) + "\n"
    assert _check_map_exit(tmp_path, missing) == 2
    # Unknown cmc_rank 99
    lines_unknown = lines[:]
    lines_unknown.append("99,FAKE,Fake,FAKE,,,mapped,ok")
    assert _check_map_exit(tmp_path, "\n".join(lines_unknown) + "\n") == 2


def test_real_symbol_map_passes_check_map() -> None:
    code = bc.main(
        [
            "--check-map",
            "--symbol-map",
            str(bc._DEFAULT_SYMBOL_MAP),
            "--universe",
            str(bc._DEFAULT_UNIVERSE),
        ]
    )
    assert code == 0


def test_out_of_window_month_never_downloaded(tmp_path: Path) -> None:
    """2025-01 (microseconds era) is listed but must not be downloaded or VOID the run."""
    key_in = "data/spot/monthly/klines/BTCUSDT/1d/BTCUSDT-1d-2022-12.zip"
    key_out = "data/spot/monthly/klines/BTCUSDT/1d/BTCUSDT-1d-2025-01.zip"
    z_in = _zip_with_days(
        tmp_path / "BTCUSDT-1d-2022-12.zip",
        [(2022, 12, d) for d in range(1, 32)],
    )

    downloaded: list[str] = []

    def fetch(url: str) -> bytes:
        # Listing only (no zip/checksum fetch expected for 2025).
        return _s3_xml([key_in, key_out]).encode()

    listed = bc.list_monthly_zip_keys("BTCUSDT", fetch_bytes=fetch)
    assert key_in in listed
    assert key_out not in listed
    assert all(k.endswith("2022-12.zip") or "2022-12" in k for k in listed)

    def list_keys(pair: str) -> list[str]:
        if pair == "BTCUSDT":
            return listed
        return []

    def download(key: str, cache_dir: Path) -> Path:
        downloaded.append(key)
        assert "2025" not in key
        # Would VOID if parsed: microsecond open time for 2025-01-01.
        if "2025" in key:
            bad = tmp_path / "bad.zip"
            buf = io.BytesIO()
            with zipfile.ZipFile(buf, "w") as zf:
                zf.writestr("k.csv", "1735689600000000,1,1,1,1,1,0\n")
            bad.write_bytes(buf.getvalue())
            return bad
        return z_in

    rows = [
        bc.SymbolMapRow(1, "BTC", "Bitcoin", "BTC", "", "", "mapped", ""),
    ]
    dates, pairs = bc.collect_coin_dates(
        rows,
        cache_dir=tmp_path / "cache",
        list_keys=list_keys,
        download_zip=download,
    )
    assert "BTCUSDT" in pairs
    assert dates
    assert not any("2025" in k for k in downloaded)


def test_in_window_microsecond_timestamps_still_void(tmp_path: Path) -> None:
    path = tmp_path / "BTCUSDT-1d-2022-12.zip"
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        # 2022-12-01 00:00:00 UTC expressed in microseconds (wrong unit for window).
        us = _ms(2022, 12, 1) * 1000
        zf.writestr("k.csv", f"{us},1,1,1,1,1,0\n")
    path.write_bytes(buf.getvalue())
    with pytest.raises(bc.CoverageVoid, match="milliseconds"):
        bc.dates_from_monthly_zip(path)
