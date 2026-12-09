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


@pytest.fixture(autouse=True)
def _empty_corporate_actions_by_default(
    tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch
) -> Path:
    """Existing tests use small universes; default production actions require BCH."""
    path = tmp_path_factory.mktemp("corp") / "corporate_actions.csv"
    path.write_text(",".join(bs._CORPORATE_ACTIONS_HEADER) + "\n", encoding="utf-8")
    monkeypatch.setattr(bs, "_DEFAULT_CORPORATE_ACTIONS", path)
    return path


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
    # Day 3 conversion (high/low = max/min of converted open/close)
    conv_open = 0.2 * 10.0
    conv_close = 0.205 * 10.5
    assert by_date["2018-01-03"][1] == repr(conv_open)
    assert by_date["2018-01-03"][2] == repr(max(conv_open, conv_close))
    assert by_date["2018-01-03"][3] == repr(min(conv_open, conv_close))
    assert by_date["2018-01-03"][4] == repr(conv_close)
    assert by_date["2018-01-03"][5] == repr(3.0 * 10.5)
    manifest = json.loads((out / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["provenance"]["converted_high_low"] == bs._CONVERTED_HIGH_LOW_NOTE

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


def _write_spin_off_actions(path: Path) -> Path:
    path.write_text(
        ",".join(bs._CORPORATE_ACTIONS_HEADER)
        + "\n"
        "BCH,spin_off,2018-11-15,2018-11-17,BCHABCUSDT,BCHSVUSDT,"
        '"1:1 credit; test note"\n',
        encoding="utf-8",
    )
    return path


def _seed_bch_spin_off_cache(cache: Path) -> None:
    """BCC through 11-15; BCHABC+BCHSV from 11-16 (listing) with full days 11-17+."""
    btc_keys = []
    for y, m, group in [
        (2018, 11, [(2018, 11, d) for d in range(14, 20)]),
    ]:
        lines = [
            _bar_line(day, o=1.0, h=1.0, low=1.0, c=1.0, quote_vol=1.0) for day in group
        ]
        btc_keys.append(_write_month_zip(cache, "BTCUSDT", y, m, lines))
    _save_listing(cache, "BTCUSDT", btc_keys, listed_before_range=True)

    bcc_key = _write_month_zip(
        cache,
        "BCCUSDT",
        2018,
        11,
        [
            _bar_line(
                (2018, 11, d),
                o=400.0,
                h=450.0,
                low=390.0,
                c=448.70,
                quote_vol=10.0,
            )
            for d in (14, 15)
        ],
    )
    # Listing day 16 + reference day 17+ for kept/spun
    abc_key = _write_month_zip(
        cache,
        "BCHABCUSDT",
        2018,
        11,
        [
            _bar_line((2018, 11, 16), o=250.0, h=255.0, low=245.0, c=250.0, quote_vol=1.0),
            _bar_line((2018, 11, 17), o=261.95, h=270.0, low=260.0, c=265.0, quote_vol=5.0),
            _bar_line((2018, 11, 18), o=266.0, h=280.0, low=265.0, c=275.0, quote_vol=6.0),
            _bar_line((2018, 11, 19), o=275.0, h=285.0, low=270.0, c=280.0, quote_vol=7.0),
        ],
    )
    sv_key = _write_month_zip(
        cache,
        "BCHSVUSDT",
        2018,
        11,
        [
            _bar_line((2018, 11, 16), o=120.0, h=125.0, low=115.0, c=120.0, quote_vol=1.0),
            _bar_line((2018, 11, 17), o=132.54, h=140.0, low=130.0, c=135.0, quote_vol=2.0),
            _bar_line((2018, 11, 18), o=136.0, h=145.0, low=135.0, c=140.0, quote_vol=2.0),
            _bar_line((2018, 11, 19), o=140.0, h=150.0, low=138.0, c=145.0, quote_vol=2.0),
        ],
    )
    for pair, keys, before in [
        ("BCCUSDT", [bcc_key], True),
        ("BCCBTC", [], False),
        ("BCHABCUSDT", [abc_key], False),
        ("BCHABCBTC", [], False),
        ("BCHUSDT", [], False),
        ("BCHBTC", [], False),
        ("BCHSVUSDT", [sv_key], False),
    ]:
        _save_listing(cache, pair, keys, listed_before_range=before)


def _bch_spin_off_inputs(tmp_path: Path) -> tuple[Path, Path, Path, ScreeningPolicy]:
    universe = _write_universe(
        tmp_path / "u.csv",
        [(1, "Bitcoin", "BTC"), (4, "Bitcoin Cash", "BCH")],
    )
    smap = _write_map(
        tmp_path / "m.csv",
        [
            "1,BTC,Bitcoin,BTC,,,mapped,ok",
            "4,BCH,Bitcoin Cash,BCC,,2018-11-15,mapped,ok",
            "4,BCH,Bitcoin Cash,BCHABC,2018-11-16,,mapped,ok",
        ],
    )
    actions = _write_spin_off_actions(tmp_path / "actions.csv")
    policy = ScreeningPolicy(
        default_start_date="2018-11-14",
        end_date="2018-11-19",
        cutoff_utc=datetime(2023, 1, 1),
        benchmark="BTC-USDT",
        interval="1D",
    )
    return universe, smap, actions, policy


def test_spin_off_factor_scales_only_from_reference_date(tmp_path: Path) -> None:
    cache = tmp_path / "cache"
    _seed_bch_spin_off_cache(cache)
    universe, smap, actions, policy = _bch_spin_off_inputs(tmp_path)

    out_adj = tmp_path / "adj"
    out_raw = tmp_path / "raw"
    empty = tmp_path / "empty_actions.csv"
    empty.write_text(",".join(bs._CORPORATE_ACTIONS_HEADER) + "\n", encoding="utf-8")

    bs.build_snapshot(
        cache_dir=cache,
        output_dir=out_adj,
        policy=policy,
        universe_path=universe,
        symbol_map_path=smap,
        corporate_actions_path=actions,
    )
    bs.build_snapshot(
        cache_dir=cache,
        output_dir=out_raw,
        policy=policy,
        universe_path=universe,
        symbol_map_path=smap,
        corporate_actions_path=empty,
    )

    factor = (261.95 + 132.54) / 261.95
    adj_lines = (out_adj / "frames" / "BCH-USDT.csv").read_text(encoding="utf-8").splitlines()
    raw_lines = (out_raw / "frames" / "BCH-USDT.csv").read_text(encoding="utf-8").splitlines()
    adj = {ln.split(",")[0]: ln.split(",") for ln in adj_lines[1:] if ln}
    raw = {ln.split(",")[0]: ln.split(",") for ln in raw_lines[1:] if ln}

    # Pre-reference rows byte-identical (including 2018-11-15)
    assert adj["2018-11-14"] == raw["2018-11-14"]
    assert adj["2018-11-15"] == raw["2018-11-15"]
    # 11-16 is listing day of BCHABC -> excluded from both
    assert "2018-11-16" not in adj and "2018-11-16" not in raw

    for day in ("2018-11-17", "2018-11-18", "2018-11-19"):
        for i in range(1, 5):  # open,high,low,close
            assert float(adj[day][i]) == pytest.approx(float(raw[day][i]) * factor)
        assert adj[day][5] == raw[day][5]  # volume untouched

    manifest = json.loads((out_adj / "manifest.json").read_text(encoding="utf-8"))
    ca = manifest["provenance"]["corporate_actions"]
    assert len(ca) == 1
    assert ca[0]["factor"] == repr(factor)
    assert ca[0]["kept_open"] == 261.95
    assert ca[0]["spun_off_open"] == 132.54


def test_spin_off_preserves_daily_returns_after_reference(tmp_path: Path) -> None:
    cache = tmp_path / "cache"
    _seed_bch_spin_off_cache(cache)
    universe, smap, actions, policy = _bch_spin_off_inputs(tmp_path)
    out_adj = tmp_path / "adj"
    out_raw = tmp_path / "raw"
    empty = tmp_path / "empty_actions.csv"
    empty.write_text(",".join(bs._CORPORATE_ACTIONS_HEADER) + "\n", encoding="utf-8")

    bs.build_snapshot(
        cache_dir=cache,
        output_dir=out_adj,
        policy=policy,
        universe_path=universe,
        symbol_map_path=smap,
        corporate_actions_path=actions,
    )
    bs.build_snapshot(
        cache_dir=cache,
        output_dir=out_raw,
        policy=policy,
        universe_path=universe,
        symbol_map_path=smap,
        corporate_actions_path=empty,
    )

    def closes(path: Path) -> dict[str, float]:
        rows = (path / "frames" / "BCH-USDT.csv").read_text(encoding="utf-8").splitlines()
        return {ln.split(",")[0]: float(ln.split(",")[4]) for ln in rows[1:] if ln}

    adj_c = closes(out_adj)
    raw_c = closes(out_raw)
    post = sorted(d for d in adj_c if d >= "2018-11-17")
    for a, b in zip(post, post[1:]):
        r_adj = adj_c[b] / adj_c[a] - 1.0
        r_raw = raw_c[b] / raw_c[a] - 1.0
        assert r_adj == pytest.approx(r_raw)


def test_spin_off_missing_or_first_bar_reference_errors(tmp_path: Path) -> None:
    cache = tmp_path / "cache"
    _seed_bch_spin_off_cache(cache)
    universe, smap, _actions, policy = _bch_spin_off_inputs(tmp_path)

    # Reference equals first bar (listing day) for kept pair.
    bad_ref = tmp_path / "bad_ref.csv"
    bad_ref.write_text(
        ",".join(bs._CORPORATE_ACTIONS_HEADER)
        + "\n"
        "BCH,spin_off,2018-11-15,2018-11-16,BCHABCUSDT,BCHSVUSDT,note\n",
        encoding="utf-8",
    )
    with pytest.raises(bs.SnapshotError, match="first bar"):
        bs.build_snapshot(
            cache_dir=cache,
            output_dir=tmp_path / "snap1",
            policy=policy,
            universe_path=universe,
            symbol_map_path=smap,
            corporate_actions_path=bad_ref,
        )

    # Missing spun-off bar on reference_date
    missing = tmp_path / "missing.csv"
    missing.write_text(
        ",".join(bs._CORPORATE_ACTIONS_HEADER)
        + "\n"
        "BCH,spin_off,2018-11-15,2018-11-17,BCHABCUSDT,MISSINGUSDT,note\n",
        encoding="utf-8",
    )
    _save_listing(cache, "MISSINGUSDT", [], listed_before_range=False)
    with pytest.raises(bs.SnapshotError, match="missing MISSINGUSDT"):
        bs.build_snapshot(
            cache_dir=cache,
            output_dir=tmp_path / "snap2",
            policy=policy,
            universe_path=universe,
            symbol_map_path=smap,
            corporate_actions_path=missing,
        )


def test_spin_off_two_builds_byte_identical(tmp_path: Path) -> None:
    cache = tmp_path / "cache"
    _seed_bch_spin_off_cache(cache)
    universe, smap, actions, policy = _bch_spin_off_inputs(tmp_path)
    out1 = tmp_path / "s1"
    out2 = tmp_path / "s2"
    bs.build_snapshot(
        cache_dir=cache,
        output_dir=out1,
        policy=policy,
        universe_path=universe,
        symbol_map_path=smap,
        corporate_actions_path=actions,
    )
    bs.build_snapshot(
        cache_dir=cache,
        output_dir=out2,
        policy=policy,
        universe_path=universe,
        symbol_map_path=smap,
        corporate_actions_path=actions,
    )
    assert bs._dir_file_map(out1) == bs._dir_file_map(out2)


def test_two_spin_offs_multiply_and_mixed_bar_removed(tmp_path: Path) -> None:
    cache = tmp_path / "cache"
    policy = ScreeningPolicy(
        default_start_date="2020-11-13",
        end_date="2020-11-20",
        cutoff_utc=datetime(2023, 1, 1),
        benchmark="BTC-USDT",
        interval="1D",
    )
    days = [(2020, 11, d) for d in range(13, 21)]
    btc_key = _write_month_zip(
        cache,
        "BTCUSDT",
        2020,
        11,
        [_bar_line(day, o=1.0, h=1.0, low=1.0, c=1.0, quote_vol=1.0) for day in days],
    )
    _save_listing(cache, "BTCUSDT", [btc_key], listed_before_range=True)

    # AAAUSDT continuous; first spin removes 11-15; second removes 11-18.
    aaa_key = _write_month_zip(
        cache,
        "AAAUSDT",
        2020,
        11,
        [
            _bar_line((2020, 11, d), o=100.0, h=110.0, low=90.0, c=105.0, quote_vol=1.0)
            for d in range(13, 21)
        ],
    )
    _save_listing(cache, "AAAUSDT", [aaa_key], listed_before_range=True)
    _save_listing(cache, "AAABTC", [], listed_before_range=False)

    # Spun pairs for two actions; reference days are not listing days.
    spun1 = _write_month_zip(
        cache,
        "AAA1USDT",
        2020,
        11,
        [
            _bar_line((2020, 11, 14), o=10.0, h=10.0, low=10.0, c=10.0, quote_vol=1.0),
            _bar_line((2020, 11, 16), o=20.0, h=20.0, low=20.0, c=20.0, quote_vol=1.0),
            _bar_line((2020, 11, 17), o=20.0, h=20.0, low=20.0, c=20.0, quote_vol=1.0),
        ],
    )
    spun2 = _write_month_zip(
        cache,
        "AAA2BUSD",
        2020,
        11,
        [
            _bar_line((2020, 11, 17), o=5.0, h=5.0, low=5.0, c=5.0, quote_vol=1.0),
            _bar_line((2020, 11, 19), o=25.0, h=25.0, low=25.0, c=25.0, quote_vol=1.0),
            _bar_line((2020, 11, 20), o=25.0, h=25.0, low=25.0, c=25.0, quote_vol=1.0),
        ],
    )
    _save_listing(cache, "AAA1USDT", [spun1], listed_before_range=True)
    _save_listing(cache, "AAA2BUSD", [spun2], listed_before_range=True)

    universe = _write_universe(tmp_path / "u.csv", [(1, "Bitcoin", "BTC"), (2, "Aaa", "AAA")])
    smap = _write_map(
        tmp_path / "m.csv",
        ["1,BTC,Bitcoin,BTC,,,mapped,ok", "2,AAA,Aaa,AAA,,,mapped,ok"],
    )
    actions = tmp_path / "actions.csv"
    actions.write_text(
        ",".join(bs._CORPORATE_ACTIONS_HEADER)
        + "\n"
        "AAA,spin_off,2020-11-14,2020-11-16,AAAUSDT,AAA1USDT,first\n"
        "AAA,spin_off,2020-11-17,2020-11-19,AAAUSDT,AAA2BUSD,second\n",
        encoding="utf-8",
    )

    out = tmp_path / "snap"
    bs.build_snapshot(
        cache_dir=cache,
        output_dir=out,
        policy=policy,
        universe_path=universe,
        symbol_map_path=smap,
        corporate_actions_path=actions,
    )
    lines = (out / "frames" / "AAA-USDT.csv").read_text(encoding="utf-8").splitlines()
    by_date = {ln.split(",")[0]: [float(x) for x in ln.split(",")[1:5]] for ln in lines[1:]}
    assert "2020-11-15" not in by_date  # mixed bar removed (first action)
    assert "2020-11-18" not in by_date  # mixed bar removed (second action)
    factor1 = (100.0 + 20.0) / 100.0  # AAAUSDT + AAA1USDT opens on 2020-11-16
    factor2 = (100.0 + 25.0) / 100.0  # AAAUSDT + AAA2BUSD opens on 2020-11-19
    # 11-16..11-17: only factor1; 11-19+: factor1 * factor2
    assert by_date["2020-11-16"][0] == pytest.approx(100.0 * factor1)
    assert by_date["2020-11-17"][0] == pytest.approx(100.0 * factor1)
    assert by_date["2020-11-19"][0] == pytest.approx(100.0 * factor1 * factor2)
    assert by_date["2020-11-20"][0] == pytest.approx(100.0 * factor1 * factor2)

    manifest = json.loads((out / "manifest.json").read_text(encoding="utf-8"))
    mixed = manifest["provenance"]["corporate_action_mixed_bars"]
    assert any(
        m["date"] == "2020-11-15" and m["reason"] == "corporate_action_mixed_bar"
        for m in mixed
    )
    assert any(
        m["date"] == "2020-11-18" and m["reason"] == "corporate_action_mixed_bar"
        for m in mixed
    )
    assert "2020-11-15" in manifest["provenance"]["gaps"]["AAA-USDT"]
    assert "2020-11-18" in manifest["provenance"]["gaps"]["AAA-USDT"]
    quotes = {a["spun_off_quote"] for a in manifest["provenance"]["corporate_actions"] if a["kind"] == "spin_off"}
    assert quotes == {"USDT", "BUSD"}


def test_spin_off_invalid_date_order_errors(tmp_path: Path) -> None:
    path = tmp_path / "bad.csv"
    path.write_text(
        ",".join(bs._CORPORATE_ACTIONS_HEADER)
        + "\n"
        "BCH,spin_off,2018-11-17,2018-11-15,BCHABCUSDT,BCHSVUSDT,note\n",
        encoding="utf-8",
    )
    with pytest.raises(bs.SnapshotError, match="last_pre_date < reference_date"):
        bs.load_corporate_actions(path, known_symbols={"BCH"})


def test_record_only_no_price_change_and_in_provenance(tmp_path: Path) -> None:
    cache = tmp_path / "cache"
    policy = ScreeningPolicy(
        default_start_date="2018-01-01",
        end_date="2018-01-03",
        cutoff_utc=datetime(2023, 1, 1),
        benchmark="BTC-USDT",
        interval="1D",
    )
    days = [(2018, 1, d) for d in (1, 2, 3)]
    for pair, price in [("BTCUSDT", 100.0), ("ETHUSDT", 10.0)]:
        key = _write_month_zip(
            cache,
            pair,
            2018,
            1,
            [
                _bar_line(
                    day,
                    o=price,
                    h=price + 1.0,
                    low=price - 1.0,
                    c=price,
                    quote_vol=1.0,
                )
                for day in days
            ],
        )
        _save_listing(cache, pair, [key], listed_before_range=True)
    _save_listing(cache, "ETHBTC", [], listed_before_range=False)

    universe = _write_universe(
        tmp_path / "u.csv", [(1, "Bitcoin", "BTC"), (2, "Ethereum", "ETH")]
    )
    smap = _write_map(
        tmp_path / "m.csv",
        ["1,BTC,Bitcoin,BTC,,,mapped,ok", "2,ETH,Ethereum,ETH,,,mapped,ok"],
    )
    empty = tmp_path / "empty.csv"
    empty.write_text(",".join(bs._CORPORATE_ACTIONS_HEADER) + "\n", encoding="utf-8")
    actions = tmp_path / "actions.csv"
    actions.write_text(
        ",".join(bs._CORPORATE_ACTIONS_HEADER)
        + "\n"
        'ETH,record_only,2018-01-01,,,,"ETHW note only"\n',
        encoding="utf-8",
    )

    out_rec = tmp_path / "rec"
    out_raw = tmp_path / "raw"
    bs.build_snapshot(
        cache_dir=cache,
        output_dir=out_rec,
        policy=policy,
        universe_path=universe,
        symbol_map_path=smap,
        corporate_actions_path=actions,
    )
    bs.build_snapshot(
        cache_dir=cache,
        output_dir=out_raw,
        policy=policy,
        universe_path=universe,
        symbol_map_path=smap,
        corporate_actions_path=empty,
    )
    assert (out_rec / "frames" / "ETH-USDT.csv").read_bytes() == (
        out_raw / "frames" / "ETH-USDT.csv"
    ).read_bytes()
    ca = json.loads((out_rec / "manifest.json").read_text(encoding="utf-8"))[
        "provenance"
    ]["corporate_actions"]
    assert any(a["kind"] == "record_only" and a["cmc_symbol"] == "ETH" for a in ca)
    assert "factor" not in next(a for a in ca if a["kind"] == "record_only")


def test_record_only_and_unknown_kind_validation(tmp_path: Path) -> None:
    known = {"ETH", "BCH"}
    empty_note = tmp_path / "empty_note.csv"
    empty_note.write_text(
        ",".join(bs._CORPORATE_ACTIONS_HEADER)
        + "\n"
        "ETH,record_only,2022-09-14,,,,\n",
        encoding="utf-8",
    )
    with pytest.raises(bs.SnapshotError, match="note must be non-empty"):
        bs.load_corporate_actions(empty_note, known_symbols=known)

    bad_kind = tmp_path / "bad_kind.csv"
    bad_kind.write_text(
        ",".join(bs._CORPORATE_ACTIONS_HEADER)
        + "\n"
        "BCH,split,2018-11-15,2018-11-17,BCHABCUSDT,BCHSVUSDT,note\n",
        encoding="utf-8",
    )
    with pytest.raises(bs.SnapshotError, match="spin_off' or 'record_only"):
        bs.load_corporate_actions(bad_kind, known_symbols=known)


def test_duplicate_utc_day_in_zip_errors(tmp_path: Path) -> None:
    cache = tmp_path / "cache"
    day = (2018, 1, 1)
    line = _bar_line(day, o=1.0, h=1.0, low=1.0, c=1.0, quote_vol=1.0)
    key = _write_month_zip(cache, "BTCUSDT", 2018, 1, [line, line])
    zip_path = cache / Path(key).name
    with pytest.raises(bs.SnapshotError, match="duplicate UTC day 2018-01-01"):
        bs._parse_kline_zip(
            zip_path,
            cutoff_utc=datetime(2023, 1, 1, tzinfo=timezone.utc),
            start_date="2018-01-01",
            end_date="2018-01-05",
        )


def test_seam_includes_previous_date(tmp_path: Path) -> None:
    cache = tmp_path / "cache"
    out = tmp_path / "snap"
    policy = _policy_short()
    days = [(2018, 1, d) for d in range(1, 6)]
    _seed_btcusdt(cache, days, price=10.0)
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
    new_key = _write_month_zip(
        cache,
        "NEWUSDT",
        2018,
        1,
        [
            _bar_line((2018, 1, 3), o=3.0, h=3.0, low=3.0, c=3.0, quote_vol=1.0),
            _bar_line((2018, 1, 4), o=3.0, h=3.0, low=3.0, c=3.0, quote_vol=1.0),
            _bar_line((2018, 1, 5), o=3.0, h=3.0, low=3.0, c=3.0, quote_vol=1.0),
        ],
    )
    for pair, keys in [("OLDUSDT", [old_key]), ("OLDBTC", []), ("NEWUSDT", [new_key]), ("NEWBTC", [])]:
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
    seam = next(
        s
        for s in result.seams
        if (s.previous_pair, s.new_pair, s.date) == ("OLDUSDT", "NEWUSDT", "2018-01-03")
    )
    assert seam.previous_date == "2018-01-02"
    manifest = json.loads((out / "manifest.json").read_text(encoding="utf-8"))
    mseam = next(
        s
        for s in manifest["provenance"]["seams"]
        if s["previous_pair"] == "OLDUSDT" and s["date"] == "2018-01-03"
    )
    assert mseam["previous_date"] == "2018-01-02"


def test_load_pair_bars_duplicate_day_across_zips_errors(tmp_path: Path) -> None:
    cache = tmp_path / "cache"
    day = (2018, 1, 15)
    line = _bar_line(day, o=1.0, h=1.0, low=1.0, c=1.0, quote_vol=1.0)
    key_a = _write_month_zip(cache, "BTCUSDT", 2018, 1, [line])
    payload = (cache / Path(key_a).name).read_bytes()
    alt_name = "BTCUSDT-extra-1d-2018-01.zip"
    (cache / alt_name).write_bytes(payload)
    ba.checksum_path_for_zip(cache / alt_name).write_text(
        f"{hashlib.sha256(payload).hexdigest()}  {alt_name}\n", encoding="utf-8"
    )
    key_b = f"data/spot/monthly/klines/BTCUSDT/1d/{alt_name}"
    ba.save_pair_listing(
        cache,
        "BTCUSDT",
        [key_a, key_b],
        fetched_at_utc="2020-01-02T03:04:05Z",
    )
    with pytest.raises(bs.SnapshotError, match="duplicate UTC day"):
        bs.load_pair_bars_offline(
            "BTCUSDT",
            cache_dir=cache,
            from_month="2018-01",
            to_month="2018-01",
            cutoff_utc=datetime(2023, 1, 1, tzinfo=timezone.utc),
            start_date="2018-01-01",
            end_date="2018-01-31",
        )


def test_load_pair_bars_month_mismatch_errors(tmp_path: Path) -> None:
    cache = tmp_path / "cache"
    # January zip contains a February bar.
    line = _bar_line((2018, 2, 1), o=1.0, h=1.0, low=1.0, c=1.0, quote_vol=1.0)
    key = _write_month_zip(cache, "AAAUSDT", 2018, 1, [line])
    _save_listing(cache, "AAAUSDT", [key], listed_before_range=False)
    with pytest.raises(bs.SnapshotError, match="does not match zip month"):
        bs.load_pair_bars_offline(
            "AAAUSDT",
            cache_dir=cache,
            from_month="2018-01",
            to_month="2018-01",
            cutoff_utc=datetime(2023, 1, 1, tzinfo=timezone.utc),
            start_date="2018-01-01",
            end_date="2018-02-28",
        )


def test_parse_kline_zip_rejects_bad_times_and_multi_csv(tmp_path: Path) -> None:
    cache = tmp_path / "cache"
    # open not at 00:00 UTC
    ot = _ms(2018, 1, 1, hour=1)
    ct = ot + 86_400_000 - 1
    line = f"{ot},1,1,1,1,1.0,{ct},1.0,10,0.5,0.5,0"
    key = _write_month_zip(cache, "AAAUSDT", 2018, 1, [line])
    zip_path = cache / Path(key).name
    with pytest.raises(bs.SnapshotError, match="00:00 UTC"):
        bs._parse_kline_zip(
            zip_path,
            cutoff_utc=datetime(2023, 1, 1, tzinfo=timezone.utc),
            start_date="2018-01-01",
            end_date="2018-01-05",
        )

    # multiple CSVs
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("a.csv", line + "\n")
        zf.writestr("b.csv", line + "\n")
    multi = cache / "multi.zip"
    multi.write_bytes(buf.getvalue())
    with pytest.raises(bs.SnapshotError, match="multiple CSV"):
        bs._parse_kline_zip(
            multi,
            cutoff_utc=datetime(2023, 1, 1, tzinfo=timezone.utc),
            start_date="2018-01-01",
            end_date="2018-01-05",
        )


def test_offline_listing_wrong_interval_errors(tmp_path: Path) -> None:
    cache = tmp_path / "cache"
    ba.save_pair_listing(
        cache,
        "AAAUSDT",
        ["data/spot/monthly/klines/AAAUSDT/1h/AAAUSDT-1h-2018-01.zip"],
        fetched_at_utc="2020-01-02T03:04:05Z",
    )
    with pytest.raises(ba.ArchiveError, match="interval"):
        ba.list_monthly_zip_keys(
            "AAAUSDT",
            from_month="2018-01",
            to_month="2018-01",
            cache_dir=cache,
            offline=True,
            interval="1d",
        )


def test_btcusdt_listing_day_inside_range_errors(tmp_path: Path) -> None:
    cache = tmp_path / "cache"
    out = tmp_path / "snap"
    policy = _policy_short()
    days = [(2018, 1, d) for d in range(1, 6)]
    lines = [
        _bar_line(day, o=10.0, h=11.0, low=9.0, c=10.0, quote_vol=1.0) for day in days
    ]
    key = _write_month_zip(cache, "BTCUSDT", 2018, 1, lines)
    _save_listing(cache, "BTCUSDT", [key], listed_before_range=False)
    universe = _write_universe(tmp_path / "u.csv", [(1, "Bitcoin", "BTC")])
    smap = _write_map(tmp_path / "m.csv", ["1,BTC,Bitcoin,BTC,,,mapped,ok"])
    with pytest.raises(bs.SnapshotError, match="BTCUSDT first"):
        bs.build_snapshot(
            cache_dir=cache,
            output_dir=out,
            policy=policy,
            universe_path=universe,
            symbol_map_path=smap,
        )


def test_spin_off_rejects_non_stable_quote(tmp_path: Path) -> None:
    cache = tmp_path / "cache"
    _seed_bch_spin_off_cache(cache)
    universe, smap, _actions, policy = _bch_spin_off_inputs(tmp_path)
    bad = tmp_path / "bad.csv"
    bad.write_text(
        ",".join(bs._CORPORATE_ACTIONS_HEADER)
        + "\n"
        "BCH,spin_off,2018-11-15,2018-11-17,BCHABCUSDT,BCHSVBTC,note\n",
        encoding="utf-8",
    )
    # Provide a BCHSVBTC bar so missing-bar does not fire first.
    svbtc = _write_month_zip(
        cache,
        "BCHSVBTC",
        2018,
        11,
        [
            _bar_line((2018, 11, 16), o=0.1, h=0.1, low=0.1, c=0.1, quote_vol=1.0),
            _bar_line((2018, 11, 17), o=0.2, h=0.2, low=0.2, c=0.2, quote_vol=1.0),
        ],
    )
    _save_listing(cache, "BCHSVBTC", [svbtc], listed_before_range=False)
    with pytest.raises(bs.SnapshotError, match="USD stablecoins"):
        bs.build_snapshot(
            cache_dir=cache,
            output_dir=tmp_path / "snap",
            policy=policy,
            universe_path=universe,
            symbol_map_path=smap,
            corporate_actions_path=bad,
        )


def test_manifest_source_pairs_and_terminal_last_dates(tmp_path: Path) -> None:
    cache = tmp_path / "cache"
    out = tmp_path / "snap"
    policy = ScreeningPolicy(
        default_start_date="2018-01-01",
        end_date="2018-01-10",
        cutoff_utc=datetime(2023, 1, 1),
        benchmark="BTC-USDT",
        interval="1D",
    )
    btc_days = [(2018, 1, d) for d in range(1, 11)]
    _seed_btcusdt(cache, btc_days, price=10.0)
    # PPT-like coin that ends early.
    ppt_days = [(2018, 1, d) for d in range(1, 5)]
    ppt = _write_month_zip(
        cache,
        "PPTBTC",
        2018,
        1,
        [
            _bar_line(day, o=0.1, h=0.1, low=0.1, c=0.1, quote_vol=1.0)
            for day in ppt_days
        ],
    )
    _save_listing(cache, "PPTBTC", [ppt], listed_before_range=True)
    _save_listing(cache, "PPTUSDT", [], listed_before_range=False)
    universe = _write_universe(
        tmp_path / "u.csv",
        [(1, "Bitcoin", "BTC"), (2, "Populous", "PPT")],
    )
    smap = _write_map(
        tmp_path / "m.csv",
        [
            "1,BTC,Bitcoin,BTC,,,mapped,ok",
            "2,PPT,Populous,PPT,,,mapped,ok",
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
    prov = manifest["provenance"]
    assert "python_version" not in prov
    assert "pandas_version" not in prov
    assert "listing_fetched_at_utc" not in prov
    assert "BTCUSDT" in prov["source_pairs"]
    assert "PPTBTC" in prov["source_pairs"]
    assert prov["terminal_last_dates"]["PPT-USDT"] == "2018-01-04"


def test_spin_off_rows_must_be_ascending_reference_date(tmp_path: Path) -> None:
    path = tmp_path / "out_of_order.csv"
    path.write_text(
        ",".join(bs._CORPORATE_ACTIONS_HEADER)
        + "\n"
        "AAA,spin_off,2020-11-17,2020-11-19,AAAUSDT,AAA2USDT,second\n"
        "AAA,spin_off,2020-11-14,2020-11-16,AAAUSDT,AAA1USDT,first\n",
        encoding="utf-8",
    )
    with pytest.raises(bs.SnapshotError, match="ascending reference_date"):
        bs.load_corporate_actions(path, known_symbols={"AAA"})
