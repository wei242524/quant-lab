"""Tests for lab.research.binance_snapshot (no network; offline cache only)."""

from __future__ import annotations

import hashlib
import io
import json
import zipfile
from datetime import datetime, timezone
from pathlib import Path

import pytest

from lab.research import binance_archive as ba
from lab.research import binance_snapshot as bs
from lab.screening.policy import ScreeningPolicy


def _ms(year: int, month: int, day: int, hour: int = 0) -> int:
    return int(
        datetime(year, month, day, hour, tzinfo=timezone.utc).timestamp() * 1000
    )


def _bar_line(
    day: tuple[int, int, int],
    *,
    o: float,
    h: float,
    low: float,
    c: float,
    quote_vol: float,
    open_time: int | None = None,
    close_time: int | None = None,
    us: bool = False,
) -> str:
    y, m, d = day
    ot = open_time if open_time is not None else _ms(y, m, d)
    ct = close_time if close_time is not None else (_ms(y, m, d) + 86_400_000 - 1)
    if us:
        ot *= 1000
        ct *= 1000
    # 12 columns; quote volume is column 8 (1-based) = index 7.
    return (
        f"{ot},{o},{h},{low},{c},1.0,{ct},{quote_vol},10,0.5,0.5,0"
    )


def _write_month_zip(
    cache_dir: Path,
    pair: str,
    year: int,
    month: int,
    lines: list[str],
) -> str:
    zip_name = f"{pair}-1d-{year:04d}-{month:02d}.zip"
    key = f"data/spot/monthly/klines/{pair}/1d/{zip_name}"
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("klines.csv", "\n".join(lines) + "\n")
    payload = buf.getvalue()
    cache_dir.mkdir(parents=True, exist_ok=True)
    zip_path = cache_dir / zip_name
    zip_path.write_bytes(payload)
    digest = hashlib.sha256(payload).hexdigest()
    ba.checksum_path_for_zip(zip_path).write_text(
        f"{digest}  {zip_name}\n", encoding="utf-8"
    )
    return key


def _save_listing(
    cache_dir: Path,
    pair: str,
    keys: list[str],
    *,
    listed_before_range: bool = True,
    prior_month: str = "2017-01",
) -> None:
    """Store a listing. By default prepend an earlier month so the pair's first
    bar is outside the snapshot range (existing tests expect full-day bars).
    """
    full = list(keys)
    if listed_before_range and keys:
        prior_key = (
            f"data/spot/monthly/klines/{pair}/1d/{pair}-1d-{prior_month}.zip"
        )
        if prior_key not in full:
            full = [prior_key, *full]
    ba.save_pair_listing(
        cache_dir, pair, full, fetched_at_utc="2020-01-02T03:04:05Z"
    )


def _write_universe(path: Path, rows: list[tuple[int, str, str]]) -> Path:
    lines = ["rank,name,symbol,note"]
    for rank, name, symbol in rows:
        lines.append(f"{rank},{name},{symbol},")
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def _write_map(path: Path, rows: list[str]) -> Path:
    header = (
        "cmc_rank,cmc_symbol,coin_name,binance_base,"
        "valid_from,valid_to,status,note"
    )
    path.write_text(header + "\n" + "\n".join(rows) + "\n", encoding="utf-8")
    return path


def _policy_short() -> ScreeningPolicy:
    return ScreeningPolicy(
        default_start_date="2018-01-01",
        end_date="2018-01-05",
        cutoff_utc=datetime(2023, 1, 1, 0, 0, 0),
        benchmark="BTC-USDT",
        interval="1D",
    )


def _raise_fetch(url: str) -> bytes:  # noqa: ARG001
    raise AssertionError(f"fetch_bytes must not be called: {url}")


@pytest.fixture(autouse=True)
def _block_archive_network(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ba, "default_fetch_bytes", _raise_fetch)


def _seed_btcusdt(cache_dir: Path, days: list[tuple[int, int, int]], price: float = 100.0) -> None:
    lines = [
        _bar_line(day, o=price, h=price + 1, low=price - 1, c=price, quote_vol=1000.0)
        for day in days
    ]
    key = _write_month_zip(cache_dir, "BTCUSDT", days[0][0], days[0][1], lines)
    _save_listing(cache_dir, "BTCUSDT", [key])


def test_two_builds_byte_identical(tmp_path: Path) -> None:
    cache = tmp_path / "cache"
    out1 = tmp_path / "snap1"
    out2 = tmp_path / "snap2"
    policy = _policy_short()
    days = [(2018, 1, d) for d in range(1, 6)]
    _seed_btcusdt(cache, days, price=10.0)
    eth_lines = [
        _bar_line(day, o=2.0, h=2.5, low=1.5, c=2.0, quote_vol=50.0) for day in days
    ]
    eth_key = _write_month_zip(cache, "ETHUSDT", 2018, 1, eth_lines)
    _save_listing(cache, "ETHUSDT", [eth_key])
    _save_listing(cache, "ETHBTC", [])

    universe = _write_universe(tmp_path / "u.csv", [(1, "Bitcoin", "BTC"), (2, "Ethereum", "ETH")])
    smap = _write_map(
        tmp_path / "m.csv",
        [
            "1,BTC,Bitcoin,BTC,,,mapped,ok",
            "2,ETH,Ethereum,ETH,,,mapped,ok",
        ],
    )

    r1 = bs.build_snapshot(
        cache_dir=cache,
        output_dir=out1,
        policy=policy,
        universe_path=universe,
        symbol_map_path=smap,
    )
    r2 = bs.build_snapshot(
        cache_dir=cache,
        output_dir=out2,
        policy=policy,
        universe_path=universe,
        symbol_map_path=smap,
    )
    assert r1.unchanged is False and r2.unchanged is False
    assert bs._dir_file_map(out1) == bs._dir_file_map(out2)


def test_usdt_preferred_and_btc_conversion_math(tmp_path: Path) -> None:
    cache = tmp_path / "cache"
    out = tmp_path / "snap"
    policy = _policy_short()
    days = [(2018, 1, d) for d in range(1, 6)]
    # BTCUSDT for conversion + benchmark
    btc_lines = [
        _bar_line(day, o=10.0, h=11.0, low=9.0, c=10.5, quote_vol=1000.0)
        for day in days
    ]
    btc_key = _write_month_zip(cache, "BTCUSDT", 2018, 1, btc_lines)
    _save_listing(cache, "BTCUSDT", [btc_key])

    # AAA: USDT on day 1-2, BTC-only on day 3-5
    aaa_usdt = [
        _bar_line((2018, 1, 1), o=1.0, h=1.1, low=0.9, c=1.05, quote_vol=7.0),
        _bar_line((2018, 1, 2), o=1.1, h=1.2, low=1.0, c=1.15, quote_vol=8.0),
    ]
    aaa_btc = [
        _bar_line((2018, 1, 3), o=0.2, h=0.21, low=0.19, c=0.205, quote_vol=3.0),
        _bar_line((2018, 1, 4), o=0.2, h=0.21, low=0.19, c=0.205, quote_vol=3.0),
        _bar_line((2018, 1, 5), o=0.2, h=0.21, low=0.19, c=0.205, quote_vol=3.0),
        # Also put USDT bars for day 3 to prove preference: if both exist, USDT wins.
        # (separate zip months same month - combine in one zip)
    ]
    # Combined AAAUSDT zip: days 1-2 only (no day 3 USDT) to test conversion.
    usdt_key = _write_month_zip(cache, "AAAUSDT", 2018, 1, aaa_usdt)
    btc_pair_key = _write_month_zip(cache, "AAABTC", 2018, 1, aaa_btc)
    _save_listing(cache, "AAAUSDT", [usdt_key])
    _save_listing(cache, "AAABTC", [btc_pair_key])

    universe = _write_universe(
        tmp_path / "u.csv", [(1, "Bitcoin", "BTC"), (99, "Asset A", "AAA")]
    )
    smap = _write_map(
        tmp_path / "m.csv",
        [
            "1,BTC,Bitcoin,BTC,,,mapped,ok",
            "99,AAA,Asset A,AAA,,,mapped,ok",
        ],
    )
    result = bs.build_snapshot(
        cache_dir=cache,
        output_dir=out,
        policy=policy,
        universe_path=universe,
        symbol_map_path=smap,
    )
    assert "AAA-USDT" in result.codes_written
    text = (out / "frames" / "AAA-USDT.csv").read_text(encoding="utf-8")
    rows = [ln.split(",") for ln in text.strip().split("\n")[1:]]
    by_date = {r[0]: r for r in rows}
    # Day 1 USDT preferred
    assert by_date["2018-01-01"][1:] == [
        repr(1.0),
        repr(1.1),
        repr(0.9),
        repr(1.05),
        repr(7.0),
    ]
    # Day 3 conversion
    assert by_date["2018-01-03"][1] == repr(0.2 * 10.0)
    assert by_date["2018-01-03"][2] == repr(0.21 * 11.0)
    assert by_date["2018-01-03"][3] == repr(0.19 * 9.0)
    assert by_date["2018-01-03"][4] == repr(0.205 * 10.5)
    assert by_date["2018-01-03"][5] == repr(3.0 * 10.5)

    # Preference: add USDT on day 3 and rebuild into a new dir
    out2 = tmp_path / "snap2"
    aaa_usdt_pref = aaa_usdt + [
        _bar_line((2018, 1, 3), o=5.0, h=5.0, low=5.0, c=5.0, quote_vol=99.0),
    ]
    _write_month_zip(cache, "AAAUSDT", 2018, 1, aaa_usdt_pref)
    bs.build_snapshot(
        cache_dir=cache,
        output_dir=out2,
        policy=policy,
        universe_path=universe,
        symbol_map_path=smap,
    )
    text2 = (out2 / "frames" / "AAA-USDT.csv").read_text(encoding="utf-8")
    row3 = [ln for ln in text2.splitlines() if ln.startswith("2018-01-03,")][0]
    assert row3.split(",")[1:] == [repr(5.0), repr(5.0), repr(5.0), repr(5.0), repr(99.0)]


def test_valid_from_to_bch_style_windows(tmp_path: Path) -> None:
    cache = tmp_path / "cache"
    out = tmp_path / "snap"
    policy = ScreeningPolicy(
        default_start_date="2018-11-14",
        end_date="2019-11-29",
        cutoff_utc=datetime(2023, 1, 1),
        benchmark="BTC-USDT",
        interval="1D",
    )
    keys_btc = []
    for y, m, group in [
        (2018, 11, [(2018, 11, d) for d in (14, 15, 16)]),
        (2019, 11, [(2019, 11, d) for d in (27, 28, 29)]),
    ]:
        lines = [
            _bar_line(day, o=1.0, h=1.0, low=1.0, c=1.0, quote_vol=1.0) for day in group
        ]
        keys_btc.append(_write_month_zip(cache, "BTCUSDT", y, m, lines))
    _save_listing(cache, "BTCUSDT", keys_btc)

    bcc_key = _write_month_zip(
        cache,
        "BCCUSDT",
        2018,
        11,
        [
            _bar_line((2018, 11, 14), o=10.0, h=10.0, low=10.0, c=10.0, quote_vol=1.0),
            _bar_line((2018, 11, 15), o=11.0, h=11.0, low=11.0, c=11.0, quote_vol=1.0),
            _bar_line((2018, 11, 16), o=99.0, h=99.0, low=99.0, c=99.0, quote_vol=1.0),
        ],
    )
    abc_key = _write_month_zip(
        cache,
        "BCHABCUSDT",
        2018,
        11,
        [
            _bar_line((2018, 11, 16), o=20.0, h=20.0, low=20.0, c=20.0, quote_vol=1.0),
        ],
    )
    abc_key2 = _write_month_zip(
        cache,
        "BCHABCUSDT",
        2019,
        11,
        [
            _bar_line((2019, 11, 27), o=21.0, h=21.0, low=21.0, c=21.0, quote_vol=1.0),
            _bar_line((2019, 11, 28), o=98.0, h=98.0, low=98.0, c=98.0, quote_vol=1.0),
        ],
    )
    bch_key = _write_month_zip(
        cache,
        "BCHUSDT",
        2019,
        11,
        [
            _bar_line((2019, 11, 28), o=30.0, h=30.0, low=30.0, c=30.0, quote_vol=1.0),
            _bar_line((2019, 11, 29), o=31.0, h=31.0, low=31.0, c=31.0, quote_vol=1.0),
        ],
    )
    for pair, keys in [
        ("BCCUSDT", [bcc_key]),
        ("BCCBTC", []),
        ("BCHABCUSDT", [abc_key, abc_key2]),
        ("BCHABCBTC", []),
        ("BCHUSDT", [bch_key]),
        ("BCHBTC", []),
    ]:
        _save_listing(cache, pair, keys)

    universe = _write_universe(
        tmp_path / "u.csv", [(1, "Bitcoin", "BTC"), (4, "Bitcoin Cash", "BCH")]
    )
    smap = _write_map(
        tmp_path / "m.csv",
        [
            "1,BTC,Bitcoin,BTC,,,mapped,ok",
            "4,BCH,Bitcoin Cash,BCC,,2018-11-15,mapped,ok",
            "4,BCH,Bitcoin Cash,BCHABC,2018-11-16,2019-11-27,mapped,ok",
            "4,BCH,Bitcoin Cash,BCH,2019-11-28,,mapped,ok",
        ],
    )
    bs.build_snapshot(
        cache_dir=cache,
        output_dir=out,
        policy=policy,
        universe_path=universe,
        symbol_map_path=smap,
    )
    text = (out / "frames" / "BCH-USDT.csv").read_text(encoding="utf-8")
    by_date = {
        ln.split(",")[0]: float(ln.split(",")[1])
        for ln in text.splitlines()[1:]
        if ln
    }
    assert by_date["2018-11-14"] == 10.0
    assert by_date["2018-11-15"] == 11.0
    assert by_date["2018-11-16"] == 20.0  # BCHABC, not BCC's 99
    assert by_date["2019-11-27"] == 21.0
    assert by_date["2019-11-28"] == 30.0  # BCH, not ABC's 98
    assert by_date["2019-11-29"] == 31.0
    manifest = json.loads((out / "manifest.json").read_text(encoding="utf-8"))
    pairs = [s["pair"] for s in manifest["provenance"]["source_segments"]["BCH-USDT"]]
    assert pairs == ["BCCUSDT", "BCHABCUSDT", "BCHUSDT"]


def test_two_bases_same_day_error(tmp_path: Path) -> None:
    cache = tmp_path / "cache"
    policy = _policy_short()
    days = [(2018, 1, 1)]
    _seed_btcusdt(cache, days)
    k1 = _write_month_zip(
        cache,
        "OLDUSDT",
        2018,
        1,
        [_bar_line((2018, 1, 1), o=1.0, h=1.0, low=1.0, c=1.0, quote_vol=1.0)],
    )
    k2 = _write_month_zip(
        cache,
        "NEWUSDT",
        2018,
        1,
        [_bar_line((2018, 1, 1), o=2.0, h=2.0, low=2.0, c=2.0, quote_vol=1.0)],
    )
    _save_listing(cache, "OLDUSDT", [k1])
    _save_listing(cache, "OLDBTC", [])
    _save_listing(cache, "NEWUSDT", [k2])
    _save_listing(cache, "NEWBTC", [])
    universe = _write_universe(tmp_path / "u.csv", [(1, "Bitcoin", "BTC"), (9, "Coin", "COIN")])
    smap = _write_map(
        tmp_path / "m.csv",
        [
            "1,BTC,Bitcoin,BTC,,,mapped,ok",
            "9,COIN,Coin,OLD,,,mapped,ok",
            "9,COIN,Coin,NEW,,,mapped,ok",
        ],
    )
    with pytest.raises(bs.SnapshotError, match="multiple bases"):
        bs.build_snapshot(
            cache_dir=cache,
            output_dir=tmp_path / "snap",
            policy=policy,
            universe_path=universe,
            symbol_map_path=smap,
        )


def test_missing_days_stay_missing_in_gaps(tmp_path: Path) -> None:
    cache = tmp_path / "cache"
    out = tmp_path / "snap"
    policy = _policy_short()
    _seed_btcusdt(cache, [(2018, 1, d) for d in range(1, 6)])
    # ETH missing day 3
    lines = [
        _bar_line((2018, 1, d), o=1.0, h=1.0, low=1.0, c=1.0, quote_vol=1.0)
        for d in (1, 2, 4, 5)
    ]
    key = _write_month_zip(cache, "ETHUSDT", 2018, 1, lines)
    _save_listing(cache, "ETHUSDT", [key])
    _save_listing(cache, "ETHBTC", [])
    universe = _write_universe(tmp_path / "u.csv", [(1, "Bitcoin", "BTC"), (2, "Ethereum", "ETH")])
    smap = _write_map(
        tmp_path / "m.csv",
        ["1,BTC,Bitcoin,BTC,,,mapped,ok", "2,ETH,Ethereum,ETH,,,mapped,ok"],
    )
    bs.build_snapshot(
        cache_dir=cache,
        output_dir=out,
        policy=policy,
        universe_path=universe,
        symbol_map_path=smap,
    )
    text = (out / "frames" / "ETH-USDT.csv").read_text(encoding="utf-8")
    dates = [ln.split(",")[0] for ln in text.splitlines()[1:]]
    assert "2018-01-03" not in dates
    manifest = json.loads((out / "manifest.json").read_text(encoding="utf-8"))
    assert "2018-01-03" in manifest["provenance"]["gaps"]["ETH-USDT"]


def test_missing_btcusdt_on_conversion_day_errors(tmp_path: Path) -> None:
    cache = tmp_path / "cache"
    policy = _policy_short()
    # BTCUSDT only day 1; AAA needs conversion on day 2
    k_btc = _write_month_zip(
        cache,
        "BTCUSDT",
        2018,
        1,
        [_bar_line((2018, 1, 1), o=1.0, h=1.0, low=1.0, c=1.0, quote_vol=1.0)],
    )
    _save_listing(cache, "BTCUSDT", [k_btc])
    _save_listing(cache, "AAAUSDT", [])
    k_aaa = _write_month_zip(
        cache,
        "AAABTC",
        2018,
        1,
        [
            _bar_line((2018, 1, 1), o=0.1, h=0.1, low=0.1, c=0.1, quote_vol=1.0),
            _bar_line((2018, 1, 2), o=0.1, h=0.1, low=0.1, c=0.1, quote_vol=1.0),
        ],
    )
    _save_listing(cache, "AAABTC", [k_aaa])
    universe = _write_universe(
        tmp_path / "u.csv", [(1, "Bitcoin", "BTC"), (99, "Asset A", "AAA")]
    )
    smap = _write_map(
        tmp_path / "m.csv",
        ["1,BTC,Bitcoin,BTC,,,mapped,ok", "99,AAA,Asset A,AAA,,,mapped,ok"],
    )
    with pytest.raises(bs.SnapshotError, match="missing BTCUSDT"):
        bs.build_snapshot(
            cache_dir=cache,
            output_dir=tmp_path / "snap",
            policy=policy,
            universe_path=universe,
            symbol_map_path=smap,
        )


def test_close_time_at_or_after_cutoff_errors(tmp_path: Path) -> None:
    cache = tmp_path / "cache"
    policy = ScreeningPolicy(
        default_start_date="2022-12-30",
        end_date="2022-12-30",
        cutoff_utc=datetime(2022, 12, 30, 12, 0, 0),
        benchmark="BTC-USDT",
        interval="1D",
    )
    # close time = end of day > noon cutoff
    line = _bar_line(
        (2022, 12, 30),
        o=1.0,
        h=1.0,
        low=1.0,
        c=1.0,
        quote_vol=1.0,
        open_time=_ms(2022, 12, 30),
        close_time=_ms(2022, 12, 30) + 86_400_000 - 1,
    )
    key = _write_month_zip(cache, "BTCUSDT", 2022, 12, [line])
    _save_listing(cache, "BTCUSDT", [key])
    universe = _write_universe(tmp_path / "u.csv", [(1, "Bitcoin", "BTC")])
    smap = _write_map(tmp_path / "m.csv", ["1,BTC,Bitcoin,BTC,,,mapped,ok"])
    with pytest.raises(bs.SnapshotError, match="not before cutoff"):
        bs.build_snapshot(
            cache_dir=cache,
            output_dir=tmp_path / "snap",
            policy=policy,
            universe_path=universe,
            symbol_map_path=smap,
        )


def test_microseconds_error(tmp_path: Path) -> None:
    cache = tmp_path / "cache"
    policy = _policy_short()
    line = _bar_line(
        (2018, 1, 1), o=1.0, h=1.0, low=1.0, c=1.0, quote_vol=1.0, us=True
    )
    key = _write_month_zip(cache, "BTCUSDT", 2018, 1, [line])
    _save_listing(cache, "BTCUSDT", [key])
    universe = _write_universe(tmp_path / "u.csv", [(1, "Bitcoin", "BTC")])
    smap = _write_map(tmp_path / "m.csv", ["1,BTC,Bitcoin,BTC,,,mapped,ok"])
    with pytest.raises(bs.SnapshotError, match="milliseconds"):
        bs.build_snapshot(
            cache_dir=cache,
            output_dir=tmp_path / "snap",
            policy=policy,
            universe_path=universe,
            symbol_map_path=smap,
        )


def test_seams_for_base_change_and_usdt_btc_switch(tmp_path: Path) -> None:
    cache = tmp_path / "cache"
    out = tmp_path / "snap"
    policy = _policy_short()
    days = [(2018, 1, d) for d in range(1, 6)]
    _seed_btcusdt(cache, days, price=10.0)
    # OLD USDT days 1-2; NEW USDT day 3; NEW BTC days 4-5 (USDT/BTC switch)
    old_key = _write_month_zip(
        cache,
        "OLDUSDT",
        2018,
        1,
        [
            _bar_line((2018, 1, 1), o=1.0, h=1.2, low=0.9, c=1.0, quote_vol=1.0),
            _bar_line((2018, 1, 2), o=1.0, h=2.1, low=0.9, c=2.0, quote_vol=1.0),
        ],
    )
    new_usdt = _write_month_zip(
        cache,
        "NEWUSDT",
        2018,
        1,
        [_bar_line((2018, 1, 3), o=3.0, h=3.0, low=3.0, c=3.0, quote_vol=1.0)],
    )
    new_btc = _write_month_zip(
        cache,
        "NEWBTC",
        2018,
        1,
        [
            _bar_line((2018, 1, 4), o=0.5, h=0.5, low=0.5, c=0.5, quote_vol=2.0),
            _bar_line((2018, 1, 5), o=0.5, h=0.5, low=0.5, c=0.5, quote_vol=2.0),
        ],
    )
    for pair, keys in [
        ("OLDUSDT", [old_key]),
        ("OLDBTC", []),
        ("NEWUSDT", [new_usdt]),
        ("NEWBTC", [new_btc]),
    ]:
        _save_listing(cache, pair, keys)

    universe = _write_universe(
        tmp_path / "u.csv", [(1, "Bitcoin", "BTC"), (9, "Coin", "COIN")]
    )
    smap = _write_map(
        tmp_path / "m.csv",
        [
            "1,BTC,Bitcoin,BTC,,,mapped,ok",
            "9,COIN,Coin,OLD,2018-01-01,2018-01-02,mapped,ok",
            "9,COIN,Coin,NEW,2018-01-03,,mapped,ok",
        ],
    )
    result = bs.build_snapshot(
        cache_dir=cache,
        output_dir=out,
        policy=policy,
        universe_path=universe,
        symbol_map_path=smap,
    )
    coin_seams = [s for s in result.seams if s.date.startswith("2018-01")]
    pairs = {(s.previous_pair, s.new_pair, s.date) for s in coin_seams}
    assert ("OLDUSDT", "NEWUSDT", "2018-01-03") in pairs
    assert ("NEWUSDT", "NEWBTC", "2018-01-04") in pairs


def test_existing_target_identical_unchanged_different_errors(tmp_path: Path) -> None:
    cache = tmp_path / "cache"
    out = tmp_path / "snap"
    policy = _policy_short()
    days = [(2018, 1, d) for d in range(1, 6)]
    _seed_btcusdt(cache, days)
    universe = _write_universe(tmp_path / "u.csv", [(1, "Bitcoin", "BTC")])
    smap = _write_map(tmp_path / "m.csv", ["1,BTC,Bitcoin,BTC,,,mapped,ok"])
    r1 = bs.build_snapshot(
        cache_dir=cache,
        output_dir=out,
        policy=policy,
        universe_path=universe,
        symbol_map_path=smap,
    )
    assert r1.unchanged is False
    r2 = bs.build_snapshot(
        cache_dir=cache,
        output_dir=out,
        policy=policy,
        universe_path=universe,
        symbol_map_path=smap,
    )
    assert r2.unchanged is True
    # Corrupt target then rebuild must error
    (out / "manifest.json").write_text("{}\n", encoding="utf-8")
    with pytest.raises(bs.SnapshotError, match="different bytes"):
        bs.build_snapshot(
            cache_dir=cache,
            output_dir=out,
            policy=policy,
            universe_path=universe,
            symbol_map_path=smap,
        )


def test_output_passes_frozen_loaders(tmp_path: Path) -> None:
    from backtest.frozen import load_frozen_benchmark, load_frozen_frames

    cache = tmp_path / "cache"
    out = tmp_path / "snap"
    policy = _policy_short()
    days = [(2018, 1, d) for d in range(1, 6)]
    _seed_btcusdt(cache, days)
    universe = _write_universe(tmp_path / "u.csv", [(1, "Bitcoin", "BTC")])
    smap = _write_map(tmp_path / "m.csv", ["1,BTC,Bitcoin,BTC,,,mapped,ok"])
    bs.build_snapshot(
        cache_dir=cache,
        output_dir=out,
        policy=policy,
        universe_path=universe,
        symbol_map_path=smap,
    )
    roots = bs._file_roots_covering(out)
    config = {
        "codes": ["BTC-USDT"],
        "start_date": policy.default_start_date,
        "end_date": policy.end_date,
        "interval": "1D",
        "benchmark": policy.benchmark,
    }
    frames, manifest = load_frozen_frames(str(out / "manifest.json"), config, roots=roots)
    assert "BTC-USDT" in frames
    assert not frames["BTC-USDT"].empty
    ref = load_frozen_benchmark(str(out / "manifest.json"), manifest, config)
    assert ref is not None
    assert ref.ticker == "BTC-USDT"
    assert not ref.prices.empty


def test_usdt_listing_day_uses_btc_conversion_seam_on_next_day(tmp_path: Path) -> None:
    """USDT first bar on D is skipped; BTC conversion used; seam on D+1."""
    cache = tmp_path / "cache"
    out = tmp_path / "snap"
    policy = _policy_short()
    days = [(2018, 1, d) for d in range(1, 6)]
    _seed_btcusdt(cache, days, price=10.0)

    # BTC pair trades all days (listed before range).
    btc_lines = [
        _bar_line(day, o=0.2, h=0.21, low=0.19, c=0.2, quote_vol=3.0) for day in days
    ]
    btc_key = _write_month_zip(cache, "AAABTC", 2018, 1, btc_lines)
    _save_listing(cache, "AAABTC", [btc_key], listed_before_range=True)

    # USDT lists on day 3 (first bar = 2018-01-03).
    usdt_lines = [
        _bar_line((2018, 1, d), o=5.0, h=5.1, low=4.9, c=5.0, quote_vol=9.0)
        for d in (3, 4, 5)
    ]
    usdt_key = _write_month_zip(cache, "AAAUSDT", 2018, 1, usdt_lines)
    _save_listing(cache, "AAAUSDT", [usdt_key], listed_before_range=False)

    universe = _write_universe(
        tmp_path / "u.csv", [(1, "Bitcoin", "BTC"), (99, "Asset A", "AAA")]
    )
    smap = _write_map(
        tmp_path / "m.csv",
        [
            "1,BTC,Bitcoin,BTC,,,mapped,ok",
            "99,AAA,Asset A,AAA,,,mapped,ok",
        ],
    )
    result = bs.build_snapshot(
        cache_dir=cache,
        output_dir=out,
        policy=policy,
        universe_path=universe,
        symbol_map_path=smap,
    )
    text = (out / "frames" / "AAA-USDT.csv").read_text(encoding="utf-8")
    by_date = {ln.split(",")[0]: ln for ln in text.splitlines()[1:] if ln}
    # Day 3: USDT excluded -> BTC conversion
    assert by_date["2018-01-03"].split(",")[1] == repr(0.2 * 10.0)
    # Day 4: USDT used
    assert by_date["2018-01-04"].split(",")[1] == repr(5.0)
    seams = {(s.previous_pair, s.new_pair, s.date) for s in result.seams}
    assert ("AAABTC", "AAAUSDT", "2018-01-04") in seams
    manifest = json.loads((out / "manifest.json").read_text(encoding="utf-8"))
    assert {"pair": "AAAUSDT", "date": "2018-01-03"} in manifest["provenance"][
        "excluded_first_bars"
    ]


def test_successor_ticker_first_bar_becomes_gap(tmp_path: Path) -> None:
    """STRAX-style: first bar on D with no other source -> no row on D, gap +1."""
    cache = tmp_path / "cache"
    out = tmp_path / "snap"
    policy = _policy_short()
    days = [(2018, 1, d) for d in range(1, 6)]
    _seed_btcusdt(cache, days)

    old_key = _write_month_zip(
        cache,
        "STRATUSDT",
        2018,
        1,
        [
            _bar_line((2018, 1, d), o=1.0, h=1.1, low=0.9, c=1.0, quote_vol=1.0)
            for d in (1, 2)
        ],
    )
    new_key = _write_month_zip(
        cache,
        "STRAXUSDT",
        2018,
        1,
        [
            _bar_line((2018, 1, d), o=2.0, h=2.1, low=1.9, c=2.0, quote_vol=1.0)
            for d in (3, 4, 5)
        ],
    )
    _save_listing(cache, "STRATUSDT", [old_key], listed_before_range=True)
    _save_listing(cache, "STRATBTC", [], listed_before_range=False)
    _save_listing(cache, "STRAXUSDT", [new_key], listed_before_range=False)
    _save_listing(cache, "STRAXBTC", [], listed_before_range=False)

    universe = _write_universe(
        tmp_path / "u.csv", [(1, "Bitcoin", "BTC"), (29, "Stratis", "STRAT")]
    )
    smap = _write_map(
        tmp_path / "m.csv",
        [
            "1,BTC,Bitcoin,BTC,,,mapped,ok",
            "29,STRAT,Stratis,STRAT,2018-01-01,2018-01-02,mapped,ok",
            "29,STRAT,Stratis,STRAX,2018-01-03,,mapped,ok",
        ],
    )
    result = bs.build_snapshot(
        cache_dir=cache,
        output_dir=out,
        policy=policy,
        universe_path=universe,
        symbol_map_path=smap,
    )
    text = (out / "frames" / "STRAT-USDT.csv").read_text(encoding="utf-8")
    dates = [ln.split(",")[0] for ln in text.splitlines()[1:] if ln]
    assert "2018-01-03" not in dates
    assert dates[0] == "2018-01-01"
    assert "2018-01-04" in dates
    manifest = json.loads((out / "manifest.json").read_text(encoding="utf-8"))
    gaps = manifest["provenance"]["gaps"]["STRAT-USDT"]
    assert "2018-01-03" in gaps
    assert result.gap_counts["STRAT-USDT"] >= 1


def test_coin_very_first_binance_bar_excluded(tmp_path: Path) -> None:
    cache = tmp_path / "cache"
    out = tmp_path / "snap"
    policy = _policy_short()
    days = [(2018, 1, d) for d in range(1, 6)]
    _seed_btcusdt(cache, days)
    lines = [
        _bar_line(day, o=1.0, h=1.1, low=0.9, c=1.0, quote_vol=1.0) for day in days
    ]
    key = _write_month_zip(cache, "ETHUSDT", 2018, 1, lines)
    _save_listing(cache, "ETHUSDT", [key], listed_before_range=False)
    _save_listing(cache, "ETHBTC", [], listed_before_range=False)
    universe = _write_universe(
        tmp_path / "u.csv", [(1, "Bitcoin", "BTC"), (2, "Ethereum", "ETH")]
    )
    smap = _write_map(
        tmp_path / "m.csv",
        ["1,BTC,Bitcoin,BTC,,,mapped,ok", "2,ETH,Ethereum,ETH,,,mapped,ok"],
    )
    bs.build_snapshot(
        cache_dir=cache,
        output_dir=out,
        policy=policy,
        universe_path=universe,
        symbol_map_path=smap,
    )
    text = (out / "frames" / "ETH-USDT.csv").read_text(encoding="utf-8")
    dates = [ln.split(",")[0] for ln in text.splitlines()[1:] if ln]
    assert dates[0] == "2018-01-02"
    assert "2018-01-01" not in dates
    manifest = json.loads((out / "manifest.json").read_text(encoding="utf-8"))
    assert {"pair": "ETHUSDT", "date": "2018-01-01"} in manifest["provenance"][
        "excluded_first_bars"
    ]


def test_listed_before_range_excludes_nothing_no_outrange_zip_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cache = tmp_path / "cache"
    out = tmp_path / "snap"
    policy = _policy_short()
    days = [(2018, 1, d) for d in range(1, 6)]
    _seed_btcusdt(cache, days)
    lines = [
        _bar_line(day, o=1.0, h=1.1, low=0.9, c=1.0, quote_vol=1.0) for day in days
    ]
    key = _write_month_zip(cache, "ETHUSDT", 2018, 1, lines)
    _save_listing(cache, "ETHUSDT", [key], listed_before_range=True)
    _save_listing(cache, "ETHBTC", [], listed_before_range=False)

    read_keys: list[str] = []
    real_dl = ba.download_zip_verified

    def tracking_dl(k: str, cache_dir: Path, **kwargs):  # noqa: ANN003
        read_keys.append(k)
        return real_dl(k, cache_dir, **kwargs)

    monkeypatch.setattr(ba, "download_zip_verified", tracking_dl)
    monkeypatch.setattr(bs.ba, "download_zip_verified", tracking_dl)

    universe = _write_universe(
        tmp_path / "u.csv", [(1, "Bitcoin", "BTC"), (2, "Ethereum", "ETH")]
    )
    smap = _write_map(
        tmp_path / "m.csv",
        ["1,BTC,Bitcoin,BTC,,,mapped,ok", "2,ETH,Ethereum,ETH,,,mapped,ok"],
    )
    bs.build_snapshot(
        cache_dir=cache,
        output_dir=out,
        policy=policy,
        universe_path=universe,
        symbol_map_path=smap,
    )
    assert all("2017-01" not in k for k in read_keys)
    text = (out / "frames" / "ETH-USDT.csv").read_text(encoding="utf-8")
    dates = [ln.split(",")[0] for ln in text.splitlines()[1:] if ln]
    assert dates[0] == "2018-01-01"
    manifest = json.loads((out / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["provenance"]["excluded_first_bars"] == []


def test_excluded_first_bars_sorted(tmp_path: Path) -> None:
    cache = tmp_path / "cache"
    out = tmp_path / "snap"
    policy = _policy_short()
    days = [(2018, 1, d) for d in range(1, 6)]
    _seed_btcusdt(cache, days)
    for pair, start_day in [("ZZZUSDT", 1), ("ETHUSDT", 2)]:
        lines = [
            _bar_line((2018, 1, d), o=1.0, h=1.1, low=0.9, c=1.0, quote_vol=1.0)
            for d in range(start_day, 6)
        ]
        key = _write_month_zip(cache, pair, 2018, 1, lines)
        _save_listing(cache, pair, [key], listed_before_range=False)
        _save_listing(cache, pair.replace("USDT", "BTC"), [], listed_before_range=False)

    universe = _write_universe(
        tmp_path / "u.csv",
        [
            (1, "Bitcoin", "BTC"),
            (2, "Ethereum", "ETH"),
            (99, "Zed", "ZZZ"),
        ],
    )
    smap = _write_map(
        tmp_path / "m.csv",
        [
            "1,BTC,Bitcoin,BTC,,,mapped,ok",
            "2,ETH,Ethereum,ETH,,,mapped,ok",
            "99,ZZZ,Zed,ZZZ,,,mapped,ok",
        ],
    )
    bs.build_snapshot(
        cache_dir=cache,
        output_dir=out,
        policy=policy,
        universe_path=universe,
        symbol_map_path=smap,
    )
    manifest = json.loads((out / "manifest.json").read_text(encoding="utf-8"))
    excluded = manifest["provenance"]["excluded_first_bars"]
    assert excluded == sorted(excluded, key=lambda x: (x["date"], x["pair"]))
    assert excluded[0]["date"] == "2018-01-01"
    assert excluded[0]["pair"] == "ZZZUSDT"
    assert any(e["pair"] == "ETHUSDT" and e["date"] == "2018-01-02" for e in excluded)


def test_two_builds_still_byte_identical_with_exclusions(tmp_path: Path) -> None:
    cache = tmp_path / "cache"
    out1 = tmp_path / "snap1"
    out2 = tmp_path / "snap2"
    policy = _policy_short()
    days = [(2018, 1, d) for d in range(1, 6)]
    _seed_btcusdt(cache, days)
    lines = [
        _bar_line(day, o=1.0, h=1.1, low=0.9, c=1.0, quote_vol=1.0) for day in days
    ]
    key = _write_month_zip(cache, "ETHUSDT", 2018, 1, lines)
    _save_listing(cache, "ETHUSDT", [key], listed_before_range=False)
    _save_listing(cache, "ETHBTC", [], listed_before_range=False)
    universe = _write_universe(
        tmp_path / "u.csv", [(1, "Bitcoin", "BTC"), (2, "Ethereum", "ETH")]
    )
    smap = _write_map(
        tmp_path / "m.csv",
        ["1,BTC,Bitcoin,BTC,,,mapped,ok", "2,ETH,Ethereum,ETH,,,mapped,ok"],
    )
    bs.build_snapshot(
        cache_dir=cache,
        output_dir=out1,
        policy=policy,
        universe_path=universe,
        symbol_map_path=smap,
    )
    bs.build_snapshot(
        cache_dir=cache,
        output_dir=out2,
        policy=policy,
        universe_path=universe,
        symbol_map_path=smap,
    )
    assert bs._dir_file_map(out1) == bs._dir_file_map(out2)
