"""Tests for lab.research.snapshot_audit (no network)."""

from __future__ import annotations

import hashlib
import io
import json
import zipfile
from datetime import datetime, timezone
from pathlib import Path

import pytest

from lab.research import binance_archive as ba
from lab.research import snapshot_audit as sa
from lab.screening.policy import ScreeningPolicy


def _ms(year: int, month: int, day: int) -> int:
    return int(
        datetime(year, month, day, tzinfo=timezone.utc).timestamp() * 1000
    )


def _bar_line(year: int, month: int, day: int) -> str:
    ot = _ms(year, month, day)
    ct = ot + 86_400_000 - 1
    return f"{ot},10.0,11.0,9.0,10.5,1.0,{ct},100.0,10,0.5,0.5,0"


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


def _save_listing(cache_dir: Path, pair: str, keys: list[str]) -> None:
    ba.save_pair_listing(
        cache_dir, pair, keys, fetched_at_utc="2020-01-02T03:04:05Z"
    )


def _policy() -> ScreeningPolicy:
    return ScreeningPolicy(
        default_start_date="2018-01-01",
        end_date="2018-01-05",
        benchmark="BTC-USDT",
        interval="1D",
    )


def _write_frame(
    path: Path,
    rows: list[tuple[str, float, float, float, float, float]],
) -> bytes:
    lines = ["date,open,high,low,close,volume"]
    for d, o, h, low, c, v in rows:
        lines.append(f"{d},{repr(o)},{repr(h)},{repr(low)},{repr(c)},{repr(v)}")
    raw = ("\n".join(lines) + "\n").encode("utf-8")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(raw)
    return raw


def _write_benchmark(path: Path, rows: list[tuple[str, float, float]]) -> bytes:
    lines = ["date,open,close"]
    for d, o, c in rows:
        lines.append(f"{d},{repr(o)},{repr(c)}")
    raw = ("\n".join(lines) + "\n").encode("utf-8")
    path.write_bytes(raw)
    return raw


def _tiny_btc_maps(tmp_path: Path) -> tuple[Path, Path]:
    universe = tmp_path / "universe.csv"
    universe.write_text("rank,name,symbol,note\n1,Bitcoin,BTC,\n", encoding="utf-8")
    smap = tmp_path / "symbol_map.csv"
    smap.write_text(
        "cmc_rank,cmc_symbol,coin_name,binance_base,valid_from,valid_to,status,note\n"
        "1,BTC,Bitcoin,BTC,,,mapped,ok\n",
        encoding="utf-8",
    )
    return universe, smap


def _seed_btc_cache_matching_frame(
    cache_dir: Path,
    frame_rows: list[tuple[str, float, float, float, float, float]],
) -> None:
    """Write BTCUSDT zip/listing matching frame OHLC; omit gap days."""
    by_month: dict[tuple[int, int], list[str]] = {}
    for d, o, h, low, c, _v in frame_rows:
        y, m, day = (int(x) for x in d.split("-"))
        ot = _ms(y, m, day)
        ct = ot + 86_400_000 - 1
        line = f"{ot},{o},{h},{low},{c},1.0,{ct},100.0,10,0.5,0.5,0"
        by_month.setdefault((y, m), []).append(line)
    keys: list[str] = []
    for (y, m), lines in sorted(by_month.items()):
        keys.append(_write_month_zip(cache_dir, "BTCUSDT", y, m, lines))
    prior = _write_month_zip(
        cache_dir,
        "BTCUSDT",
        2017,
        12,
        [_bar_line(2017, 12, 1)],
    )
    _save_listing(cache_dir, "BTCUSDT", [prior, *keys])


def _clean_snapshot(tmp_path: Path) -> Path:
    snap = tmp_path / "snap"
    frames_dir = snap / "frames"
    frame_rows = [
        ("2018-01-01", 10.0, 11.0, 9.0, 10.5, 100.0),
        ("2018-01-02", 10.5, 12.0, 10.0, 11.0, 110.0),
        ("2018-01-03", 11.0, 11.5, 10.5, 11.2, 120.0),
        ("2018-01-05", 11.2, 13.0, 11.0, 12.0, 130.0),  # gap on 01-04
    ]
    raw = _write_frame(frames_dir / "BTC-USDT.csv", frame_rows)
    bench = _write_benchmark(
        snap / "benchmark_prices.csv",
        [(d, o, c) for d, o, _h, _l, c, _v in frame_rows],
    )
    manifest = {
        "schema_version": 1,
        "interval": "1D",
        "frames": {
            "BTC-USDT": {
                "path": "frames/BTC-USDT.csv",
                "sha256": hashlib.sha256(raw).hexdigest(),
                "rows": len(frame_rows),
            }
        },
        "benchmark_input": {
            "path": "benchmark_prices.csv",
            "ticker": "BTC-USDT",
            "sha256": hashlib.sha256(bench).hexdigest(),
        },
        "provenance": {
            "source_pairs": ["BTCUSDT"],
            "source_segments": {
                "BTC-USDT": [
                    {
                        "pair": "BTCUSDT",
                        "converted": False,
                        "first_date": "2018-01-01",
                        "last_date": "2018-01-05",
                    }
                ]
            },
            "gaps": {"BTC-USDT": ["2018-01-04"]},
            "seams": [],
            "excluded_first_bars": [],
            "corporate_action_mixed_bars": [],
            "corporate_actions": [],
            "terminal_last_dates": {},
            "coins_with_no_data": [],
        },
    }
    (snap / "manifest.json").write_text(
        json.dumps(manifest, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    return snap


def _hard_check(
    snap: Path,
    tmp_path: Path,
    *,
    cache: Path | None = None,
) -> list[sa.Violation]:
    universe, smap = _tiny_btc_maps(tmp_path)
    cache_dir = cache if cache is not None else (tmp_path / "empty_cache")
    cache_dir.mkdir(parents=True, exist_ok=True)
    return sa.hard_check_snapshot(
        snap,
        policy=_policy(),
        cache_dir=cache_dir,
        symbol_map_path=smap,
        universe_path=universe,
    )


@pytest.fixture(autouse=True)
def _block_network(monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(url: str) -> dict:  # noqa: ARG001
        raise AssertionError(f"network must not be called: {url}")

    monkeypatch.setattr(sa, "default_okx_fetch_json", boom)
    monkeypatch.setattr(sa, "urlopen", lambda *a, **k: (_ for _ in ()).throw(
        AssertionError("urlopen called")
    ))


def test_hard_check_ohlc_order(tmp_path: Path) -> None:
    snap = _clean_snapshot(tmp_path)
    path = snap / "frames" / "BTC-USDT.csv"
    raw = _write_frame(
        path,
        [
            ("2018-01-01", 10.0, 9.0, 8.0, 10.5, 1.0),  # high < max(o,c)
        ],
    )
    manifest = json.loads((snap / "manifest.json").read_text(encoding="utf-8"))
    manifest["frames"]["BTC-USDT"]["sha256"] = hashlib.sha256(raw).hexdigest()
    manifest["frames"]["BTC-USDT"]["rows"] = 1
    (snap / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    violations = _hard_check(snap, tmp_path)
    assert any("high < max" in v.message for v in violations)


def test_hard_check_non_positive_and_nan(tmp_path: Path) -> None:
    snap = _clean_snapshot(tmp_path)
    path = snap / "frames" / "BTC-USDT.csv"
    # Manual CSV with NaN and non-positive
    text = (
        "date,open,high,low,close,volume\n"
        "2018-01-01,nan,11.0,9.0,10.0,1.0\n"
        "2018-01-02,0.0,11.0,9.0,10.0,1.0\n"
        "2018-01-03,10.0,11.0,9.0,10.0,-1.0\n"
    )
    raw = text.encode("utf-8")
    path.write_bytes(raw)
    manifest = json.loads((snap / "manifest.json").read_text(encoding="utf-8"))
    manifest["frames"]["BTC-USDT"]["sha256"] = hashlib.sha256(raw).hexdigest()
    manifest["frames"]["BTC-USDT"]["rows"] = 3
    (snap / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    violations = _hard_check(snap, tmp_path)
    msgs = " ".join(v.message for v in violations)
    assert "open not finite/>0" in msgs
    assert "volume not finite/>=0" in msgs


def test_hard_check_duplicate_and_out_of_range_date(tmp_path: Path) -> None:
    snap = _clean_snapshot(tmp_path)
    path = snap / "frames" / "BTC-USDT.csv"
    raw = _write_frame(
        path,
        [
            ("2018-01-01", 10.0, 11.0, 9.0, 10.0, 1.0),
            ("2018-01-01", 10.0, 11.0, 9.0, 10.5, 1.0),
            ("2017-12-31", 10.0, 11.0, 9.0, 10.0, 1.0),
        ],
    )
    manifest = json.loads((snap / "manifest.json").read_text(encoding="utf-8"))
    manifest["frames"]["BTC-USDT"]["sha256"] = hashlib.sha256(raw).hexdigest()
    manifest["frames"]["BTC-USDT"]["rows"] = 3
    (snap / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    violations = _hard_check(snap, tmp_path)
    msgs = " ".join(f"{v.where}:{v.message}" for v in violations)
    assert "duplicate dates" in msgs
    assert "out of policy range" in msgs


def test_hard_check_sha256_and_row_count(tmp_path: Path) -> None:
    snap = _clean_snapshot(tmp_path)
    manifest = json.loads((snap / "manifest.json").read_text(encoding="utf-8"))
    manifest["frames"]["BTC-USDT"]["sha256"] = "0" * 64
    manifest["frames"]["BTC-USDT"]["rows"] = 999
    (snap / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    violations = _hard_check(snap, tmp_path)
    assert any("sha256 mismatch" in v.message for v in violations)
    assert any("row count mismatch" in v.message for v in violations)


def test_clean_snapshot_audit_exit_0(tmp_path: Path) -> None:
    snap = _clean_snapshot(tmp_path)
    frame_rows = [
        ("2018-01-01", 10.0, 11.0, 9.0, 10.5, 100.0),
        ("2018-01-02", 10.5, 12.0, 10.0, 11.0, 110.0),
        ("2018-01-03", 11.0, 11.5, 10.5, 11.2, 120.0),
        ("2018-01-05", 11.2, 13.0, 11.0, 12.0, 130.0),
    ]
    cache = tmp_path / "cache"
    _seed_btc_cache_matching_frame(cache, frame_rows)
    universe, smap = _tiny_btc_maps(tmp_path)
    # run_audit uses production symbol map; call hard_check with tiny maps.
    assert (
        sa.hard_check_snapshot(
            snap,
            policy=_policy(),
            cache_dir=cache,
            symbol_map_path=smap,
            universe_path=universe,
        )
        == []
    )


def test_top_returns_ordering_pairs_and_across_gap(tmp_path: Path) -> None:
    snap = _clean_snapshot(tmp_path)
    # Add ETH with a huge jump for top ranking
    eth_rows = [
        ("2018-01-01", 1.0, 1.1, 0.9, 1.0, 1.0),
        ("2018-01-02", 1.0, 1.1, 0.9, 2.0, 1.0),  # +100%
    ]
    eth_raw = _write_frame(snap / "frames" / "ETH-USDT.csv", eth_rows)
    manifest = json.loads((snap / "manifest.json").read_text(encoding="utf-8"))
    manifest["frames"]["ETH-USDT"] = {
        "path": "frames/ETH-USDT.csv",
        "sha256": hashlib.sha256(eth_raw).hexdigest(),
        "rows": 2,
    }
    manifest["provenance"]["source_segments"]["ETH-USDT"] = [
        {
            "pair": "ETHUSDT",
            "converted": False,
            "first_date": "2018-01-01",
            "last_date": "2018-01-02",
        }
    ]
    # BTC has a gap between 01-03 and 01-05
    manifest["provenance"]["source_segments"]["BTC-USDT"] = [
        {
            "pair": "BTCUSDT",
            "converted": False,
            "first_date": "2018-01-01",
            "last_date": "2018-01-03",
        },
        {
            "pair": "BTCBTCX",
            "converted": True,
            "first_date": "2018-01-05",
            "last_date": "2018-01-05",
        },
    ]
    (snap / "manifest.json").write_text(
        json.dumps(manifest, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    frames = sa.load_frames(snap, manifest)
    hits = sa.top_abs_returns(frames, manifest["provenance"], n=20)
    assert hits[0].code == "ETH-USDT"
    assert hits[0].abs_return == pytest.approx(1.0)
    assert hits[0].prev_pair == "ETHUSDT"
    assert hits[0].pair == "ETHUSDT"
    gap_hits = [h for h in hits if h.across_gap]
    assert any(h.code == "BTC-USDT" and h.date == "2018-01-05" for h in gap_hits)
    btc_gap = next(h for h in gap_hits if h.code == "BTC-USDT" and h.date == "2018-01-05")
    assert btc_gap.prev_pair == "BTCUSDT"
    assert btc_gap.pair == "BTCBTCX"


def test_early_ended_pairs(tmp_path: Path) -> None:
    """Source switch still trading is not reported; missing/later D+1 is."""
    cache = tmp_path / "cache"
    cutoff = datetime(2023, 1, 1, 0, 0, 0)

    # OLDUSDT keeps trading on 2018-01-03 (source switch, not early-ended).
    old_key = _write_month_zip(
        cache,
        "OLDUSDT",
        2018,
        1,
        [_bar_line(2018, 1, d) for d in (1, 2, 3, 4, 5)],
    )
    _save_listing(cache, "OLDUSDT", [old_key])

    # DEADUSDT stops after 2018-01-02 (no bar on 2018-01-03).
    dead_key = _write_month_zip(
        cache,
        "DEADUSDT",
        2018,
        1,
        [_bar_line(2018, 1, d) for d in (1, 2)],
    )
    _save_listing(cache, "DEADUSDT", [dead_key])

    # LATEUSDT next bar is after D+1 (gap / later than D+1).
    late_key = _write_month_zip(
        cache,
        "LATEUSDT",
        2018,
        1,
        [_bar_line(2018, 1, 1), _bar_line(2018, 1, 2), _bar_line(2018, 1, 5)],
    )
    _save_listing(cache, "LATEUSDT", [late_key])

    # NEWUSDT continues through end_date — never a candidate.
    new_key = _write_month_zip(
        cache,
        "NEWUSDT",
        2018,
        1,
        [_bar_line(2018, 1, d) for d in (3, 4, 5)],
    )
    _save_listing(cache, "NEWUSDT", [new_key])

    provenance = {
        "source_segments": {
            "BTC-USDT": [
                {
                    "pair": "OLDUSDT",
                    "converted": False,
                    "first_date": "2018-01-01",
                    "last_date": "2018-01-02",
                },
                {
                    "pair": "NEWUSDT",
                    "converted": False,
                    "first_date": "2018-01-03",
                    "last_date": "2018-01-05",
                },
            ],
            "AAA-USDT": [
                {
                    "pair": "DEADUSDT",
                    "converted": False,
                    "first_date": "2018-01-01",
                    "last_date": "2018-01-02",
                }
            ],
            "BBB-USDT": [
                {
                    "pair": "LATEUSDT",
                    "converted": False,
                    "first_date": "2018-01-01",
                    "last_date": "2018-01-02",
                }
            ],
        }
    }
    early = sa.early_ended_pairs(
        provenance,
        "2018-01-05",
        cache_dir=cache,
        cutoff_utc=cutoff,
    )
    assert ("BTC-USDT", "OLDUSDT", "2018-01-02") not in early
    assert all(p != "NEWUSDT" for _c, p, _d in early)
    assert ("AAA-USDT", "DEADUSDT", "2018-01-02") in early
    assert ("BBB-USDT", "LATEUSDT", "2018-01-02") in early


def test_audit_never_calls_network(tmp_path: Path) -> None:
    snap = _clean_snapshot(tmp_path)
    # Autouse fixture already makes fetch raise; audit must still succeed offline.
    frame_rows = [
        ("2018-01-01", 10.0, 11.0, 9.0, 10.5, 100.0),
        ("2018-01-02", 10.5, 12.0, 10.0, 11.0, 110.0),
        ("2018-01-03", 11.0, 11.5, 10.5, 11.2, 120.0),
        ("2018-01-05", 11.2, 13.0, 11.0, 12.0, 130.0),
    ]
    cache = tmp_path / "cache"
    _seed_btc_cache_matching_frame(cache, frame_rows)
    universe, smap = _tiny_btc_maps(tmp_path)
    assert (
        sa.main(
            [
                "audit",
                "--snapshot",
                str(snap),
                "--cache-dir",
                str(cache),
                "--symbol-map",
                str(smap),
                "--universe",
                str(universe),
            ]
        )
        == 0
    )


def test_cross_check_uses_okx_instids_absent_is_no_mapping(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    snap = _clean_snapshot(tmp_path)
    eth_rows = [
        ("2018-01-01", 1.0, 1.1, 0.9, 1.0, 1.0),
        ("2018-01-02", 1.0, 1.1, 0.9, 1.0, 1.0),
    ]
    eth_raw = _write_frame(snap / "frames" / "ETH-USDT.csv", eth_rows)
    manifest = json.loads((snap / "manifest.json").read_text(encoding="utf-8"))
    manifest["frames"]["ETH-USDT"] = {
        "path": "frames/ETH-USDT.csv",
        "sha256": hashlib.sha256(eth_raw).hexdigest(),
        "rows": 2,
    }
    (snap / "manifest.json").write_text(
        json.dumps(manifest, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )

    instids = tmp_path / "okx_instids.csv"
    # BTC mapped; ETH absent from file -> "no OKX mapping"
    instids.write_text(
        "cmc_symbol,okx_inst_id,evidence\n"
        "BTC,BTC-USDT,test evidence\n",
        encoding="utf-8",
    )

    def fake_fetch(url: str) -> dict:
        if "instId=BTC-USDT" in url:
            return {
                "code": "0",
                "data": [
                    ["1514851200000", "10", "11", "9", "11.0", "0", "0", "0", "1"],
                    ["1514764800000", "10", "11", "9", "10.5", "0", "0", "0", "1"],
                ],
            }
        raise AssertionError(f"unexpected fetch for unmapped code: {url}")

    code = sa.run_cross_check(
        snap,
        policy=_policy(),
        okx_instids_path=instids,
        fetch_json=fake_fetch,
        throttle=sa._OkxHistoryThrottle(sleeper=lambda _s: None),
    )
    assert code == 0
    out = capsys.readouterr().out
    assert "ETH-USDT" in out and "no OKX mapping" in out
    mapping = sa.load_okx_instid_map(instids)
    assert mapping["BTC"] == "BTC-USDT"
    assert "ETH" not in mapping


def test_cross_check_diff_math_flagging_and_no_mapping(tmp_path: Path) -> None:
    snap = _clean_snapshot(tmp_path)
    # Extend snapshot with ETH (no mapping) and BCH
    eth_rows = [
        ("2018-01-01", 1.0, 1.1, 0.9, 1.0, 1.0),
        ("2018-01-02", 1.0, 1.1, 0.9, 1.0, 1.0),
    ]
    eth_raw = _write_frame(snap / "frames" / "ETH-USDT.csv", eth_rows)
    bch_rows = [
        ("2018-01-01", 10.0, 11.0, 9.0, 10.0, 1.0),
        ("2018-01-02", 10.0, 11.0, 9.0, 10.0, 1.0),
        ("2018-01-03", 20.0, 21.0, 19.0, 20.0, 1.0),  # post-reference adjusted
    ]
    bch_raw = _write_frame(snap / "frames" / "BCH-USDT.csv", bch_rows)
    manifest = json.loads((snap / "manifest.json").read_text(encoding="utf-8"))
    manifest["frames"]["ETH-USDT"] = {
        "path": "frames/ETH-USDT.csv",
        "sha256": hashlib.sha256(eth_raw).hexdigest(),
        "rows": 2,
    }
    manifest["frames"]["BCH-USDT"] = {
        "path": "frames/BCH-USDT.csv",
        "sha256": hashlib.sha256(bch_raw).hexdigest(),
        "rows": 3,
    }
    manifest["provenance"]["corporate_actions"] = [
        {
            "cmc_symbol": "BCH",
            "kind": "spin_off",
            "reference_date": "2018-01-03",
            "last_pre_date": "2018-01-01",
            "kept_pair": "BCHABCUSDT",
            "spun_off_pair": "BCHSVUSDT",
            "note": "test",
            "kept_open": 1.0,
            "spun_off_open": 1.0,
            "factor": "2.0",
        }
    ]
    (snap / "manifest.json").write_text(
        json.dumps(manifest, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )

    instids = tmp_path / "okx_instids.csv"
    instids.write_text(
        "cmc_symbol,okx_inst_id,evidence\n"
        "BTC,BTC-USDT,test\n"
        "BCH,BCH-USDT,test\n",
        encoding="utf-8",
    )

    def fake_fetch(url: str) -> dict:
        if "instId=BTC-USDT" in url:
            # Short history: only two days (not flagged as mismatch for missing days)
            return {
                "code": "0",
                "data": [
                    # newest first: 2018-01-02 close 11.0 matches snap ~0
                    ["1514851200000", "10.5", "12", "10", "11.0", "0", "0", "0", "1"],
                    ["1514764800000", "10", "11", "9", "10.5", "0", "0", "0", "1"],
                ],
            }
        if "instId=BCH-USDT" in url:
            return {
                "code": "0",
                "data": [
                    ["1514937600000", "10", "11", "9", "10.0", "0", "0", "0", "1"],  # 01-03
                    ["1514851200000", "10", "11", "9", "10.0", "0", "0", "0", "1"],  # 01-02
                    ["1514764800000", "10", "11", "9", "10.0", "0", "0", "0", "1"],  # 01-01
                ],
            }
        return {"code": "0", "data": []}

    # Verify timestamps: 2018-01-01 00:00 UTC = 1514764800000
    assert sa._ms_to_utc_date(1514764800000) == "2018-01-01"
    assert sa._ms_to_utc_date(1514851200000) == "2018-01-02"
    assert sa._ms_to_utc_date(1514937600000) == "2018-01-03"

    # BTC snap closes: 10.5, 11.0, 11.2, 12.0 — OKX only 10.5, 11.0
    # Add a flagged day by making OKX close diverge on 01-02 in a dedicated call

    def fake_fetch_flagged(url: str) -> dict:
        if "instId=BTC-USDT" in url:
            return {
                "code": "0",
                "data": [
                    # 01-02: OKX close 5.0 vs snap 11.0 -> large diff
                    ["1514851200000", "10", "11", "9", "5.0", "0", "0", "0", "1"],
                    ["1514764800000", "10", "11", "9", "10.5", "0", "0", "0", "1"],
                ],
            }
        return fake_fetch(url)

    code = sa.run_cross_check(
        snap,
        policy=_policy(),
        okx_instids_path=instids,
        fetch_json=fake_fetch_flagged,
        throttle=sa._OkxHistoryThrottle(sleeper=lambda _s: None),
    )
    assert code == 0

    # Factor-adjusted spin-off day: snap close/factor matches OKX.
    snap_c = {"2018-01-01": 10.0, "2018-01-02": 10.0, "2018-01-03": 10.0}
    okx_c = {"2018-01-01": 10.0, "2018-01-02": 10.0, "2018-01-03": 10.0}
    overlap, med, mx, flagged = sa.compare_code_closes(snap_c, okx_c)
    assert overlap == 3
    assert mx == pytest.approx(0.0)
    assert flagged == []

    # Diff math / 3% flag
    overlap, med, mx, flagged = sa.compare_code_closes(
        {"2018-01-01": 10.5, "2018-01-02": 11.0},
        {"2018-01-01": 10.5, "2018-01-02": 5.0},
    )
    assert overlap == 2
    assert mx == pytest.approx(abs(11.0 / 5.0 - 1.0))
    assert "2018-01-02" in flagged

    mapping = sa.load_okx_instid_map(instids)
    assert "ETH" not in mapping
    assert mapping["BTC"] == "BTC-USDT"


def test_cross_check_short_okx_history_not_flagged_as_mismatch(tmp_path: Path) -> None:
    snap = _clean_snapshot(tmp_path)
    instids = tmp_path / "okx_instids.csv"
    instids.write_text(
        "cmc_symbol,okx_inst_id,evidence\nBTC,BTC-USDT,test\n",
        encoding="utf-8",
    )

    def short_history(url: str) -> dict:  # noqa: ARG001
        return {
            "code": "0",
            "data": [
                ["1514851200000", "10", "11", "9", "11.0", "0", "0", "0", "1"],
                ["1514764800000", "10", "11", "9", "10.5", "0", "0", "0", "1"],
            ],
        }

    rows_holder: list[sa.CrossCheckRow] = []

    # Capture via run_cross_check return code and compare_code_closes semantics
    code = sa.run_cross_check(
        snap,
        policy=_policy(),
        okx_instids_path=instids,
        fetch_json=short_history,
        throttle=sa._OkxHistoryThrottle(sleeper=lambda _s: None),
    )
    assert code == 0
    # Missing OKX days 01-03 and 01-05 must not create flagged diffs
    snap_c = {r.date: r.close for r in sa.load_frames(snap, sa.load_manifest(snap))["BTC-USDT"].rows}
    okx_c = {"2018-01-01": 10.5, "2018-01-02": 11.0}
    overlap, _med, mx, flagged = sa.compare_code_closes(snap_c, okx_c)
    assert overlap == 2
    assert mx == pytest.approx(0.0)
    assert flagged == []
    assert rows_holder == []  # silence unused if kept


def test_cross_check_network_error_exit_2(tmp_path: Path) -> None:
    snap = _clean_snapshot(tmp_path)
    instids = tmp_path / "okx_instids.csv"
    instids.write_text(
        "cmc_symbol,okx_inst_id,evidence\nBTC,BTC-USDT,test\n",
        encoding="utf-8",
    )

    def boom(url: str) -> dict:  # noqa: ARG001
        raise sa.AuditError("network failure after retries")

    code = sa.run_cross_check(
        snap,
        policy=_policy(),
        okx_instids_path=instids,
        fetch_json=boom,
        throttle=sa._OkxHistoryThrottle(sleeper=lambda _s: None),
    )
    assert code == 2


# --- halts (1h short-day report) ---------------------------------------------


def _ms_h(year: int, month: int, day: int, hour: int = 0) -> int:
    return int(
        datetime(year, month, day, hour, tzinfo=timezone.utc).timestamp() * 1000
    )


def _hourly_bar_line(year: int, month: int, day: int, hour: int) -> str:
    ot = _ms_h(year, month, day, hour)
    ct = ot + 3_600_000 - 1
    return f"{ot},10.0,11.0,9.0,10.5,1.0,{ct},100.0,10,0.5,0.5,0"


def _hourly_zip_bytes(hours: list[tuple[int, int, int, int]]) -> bytes:
    """Build a monthly 1h zip from (year, month, day, hour) open times."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        lines = [_hourly_bar_line(y, m, d, h) for y, m, d, h in hours]
        zf.writestr("klines.csv", "\n".join(lines) + "\n")
    return buf.getvalue()


def _s3_list_xml(keys: list[str]) -> bytes:
    parts = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        '<ListBucketResult xmlns="http://s3.amazonaws.com/doc/2006-03-01/">',
    ]
    for key in keys:
        parts.append(f"<Contents><Key>{key}</Key></Contents>")
    parts.append("<IsTruncated>false</IsTruncated></ListBucketResult>")
    return "".join(parts).encode()


def _halts_policy() -> ScreeningPolicy:
    return ScreeningPolicy(
        default_start_date="2018-01-01",
        end_date="2018-01-03",
        benchmark="BTC-USDT",
        interval="1D",
    )


def test_count_hourly_bars_by_utc_day(tmp_path: Path) -> None:
    payload = _hourly_zip_bytes(
        [(2018, 1, 1, h) for h in range(20)]
        + [(2018, 1, 2, h) for h in range(24)]
    )
    path = tmp_path / "BTCUSDT-1h-2018-01.zip"
    path.write_bytes(payload)
    counts = sa.count_hourly_bars_by_utc_day(path)
    assert counts["2018-01-01"] == 20
    assert counts["2018-01-02"] == 24


def test_halt_label_both_one_and_long() -> None:
    assert sa.halt_label(20, 20) == "both short"
    assert sa.halt_label(23, 24) == "one pair short"
    assert sa.halt_label(24, 22) == "one pair short"
    assert sa.halt_label(18, 24) == "one pair short long"
    assert sa.halt_label(10, 12) == "both short long"
    assert sa.halt_label(19, 19) == "both short"


def test_halts_labels_and_1h_listings_leave_1d_untouched(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cache_root = tmp_path / "binance_cache"
    cache_root.mkdir()
    # Pre-existing 1d listing that must not be rewritten.
    one_d_key = "data/spot/monthly/klines/BTCUSDT/1d/BTCUSDT-1d-2018-01.zip"
    ba.save_pair_listing(
        cache_root,
        "BTCUSDT",
        [one_d_key],
        fetched_at_utc="2019-01-01T00:00:00Z",
    )
    one_d_listing = ba.listing_path(cache_root, "BTCUSDT")
    one_d_before = one_d_listing.read_text(encoding="utf-8")

    btc_key = "data/spot/monthly/klines/BTCUSDT/1h/BTCUSDT-1h-2018-01.zip"
    eth_key = "data/spot/monthly/klines/ETHUSDT/1h/ETHUSDT-1h-2018-01.zip"
    # Day1: both short, long (18/17). Day2: one pair short (23/24). Day3: full.
    btc_hours = (
        [(2018, 1, 1, h) for h in range(18)]
        + [(2018, 1, 2, h) for h in range(23)]
        + [(2018, 1, 3, h) for h in range(24)]
    )
    eth_hours = (
        [(2018, 1, 1, h) for h in range(17)]
        + [(2018, 1, 2, h) for h in range(24)]
        + [(2018, 1, 3, h) for h in range(24)]
    )
    payloads = {
        btc_key: _hourly_zip_bytes(btc_hours),
        eth_key: _hourly_zip_bytes(eth_hours),
    }
    digests = {k: hashlib.sha256(v).hexdigest() for k, v in payloads.items()}

    def fetch(url: str) -> bytes:
        if "prefix=" in url and "BTCUSDT" in url and "1h" in url:
            return _s3_list_xml([btc_key])
        if "prefix=" in url and "ETHUSDT" in url and "1h" in url:
            return _s3_list_xml([eth_key])
        if url.endswith(".CHECKSUM"):
            key = url.removeprefix("https://data.binance.vision/").removesuffix(
                ".CHECKSUM"
            )
            name = Path(key).name
            return f"{digests[key]}  {name}\n".encode()
        if "data.binance.vision/" in url and url.endswith(".zip"):
            key = url.removeprefix("https://data.binance.vision/")
            return payloads[key]
        raise AssertionError(f"unexpected url: {url}")

    code = sa.run_halts(
        policy=_halts_policy(),
        cache_dir=cache_root,
        fetch_bytes=fetch,
    )
    assert code == 0
    out = capsys.readouterr().out
    assert "2018-01-01\t18\t17\tboth short long" in out
    assert "2018-01-02\t23\t24\tone pair short" in out
    assert not any(line.startswith("2018-01-03\t") for line in out.splitlines())

    hourly = sa.hourly_cache_dir(cache_root)
    assert (hourly / "_listings" / "BTCUSDT.json").is_file()
    assert (hourly / "_listings" / "ETHUSDT.json").is_file()
    assert (hourly / "BTCUSDT-1h-2018-01.zip").is_file()
    assert (hourly / "ETHUSDT-1h-2018-01.zip").is_file()
    # 1d listing untouched; no 1d zip written by halts.
    assert one_d_listing.read_text(encoding="utf-8") == one_d_before
    assert not (cache_root / "BTCUSDT-1h-2018-01.zip").exists()
    assert not (cache_root / "_listings" / "ETHUSDT.json").exists()


def test_hard_check_large_jump_requires_matching_corporate_action(
    tmp_path: Path,
) -> None:
    snap = _clean_snapshot(tmp_path)
    # Replace BTC frame with a large open jump across a pair change.
    rows = [
        ("2018-01-01", 10.0, 11.0, 9.0, 10.0, 1.0),
        ("2018-01-02", 8.0, 9.0, 7.0, 8.0, 1.0),  # open/prev_close = 0.8
    ]
    raw = _write_frame(snap / "frames" / "BTC-USDT.csv", rows)
    bench = _write_benchmark(
        snap / "benchmark_prices.csv",
        [(d, o, c) for d, o, _h, _l, c, _v in rows],
    )
    manifest = json.loads((snap / "manifest.json").read_text(encoding="utf-8"))
    manifest["frames"]["BTC-USDT"] = {
        "path": "frames/BTC-USDT.csv",
        "sha256": hashlib.sha256(raw).hexdigest(),
        "rows": 2,
    }
    manifest["benchmark_input"]["sha256"] = hashlib.sha256(bench).hexdigest()
    manifest["provenance"]["source_segments"]["BTC-USDT"] = [
        {
            "pair": "BTCUSDT",
            "converted": False,
            "first_date": "2018-01-01",
            "last_date": "2018-01-01",
        },
        {
            "pair": "BTCBTC",
            "converted": True,
            "first_date": "2018-01-02",
            "last_date": "2018-01-02",
        },
    ]
    manifest["provenance"]["gaps"] = {"BTC-USDT": []}
    manifest["provenance"]["seams"] = [
        {
            "date": "2018-01-02",
            "previous_date": "2018-01-01",
            "previous_pair": "BTCUSDT",
            "new_pair": "BTCBTC",
            "previous_close": 10.0,
            "new_open": 8.0,
            "ratio": 0.8,
        }
    ]
    (snap / "manifest.json").write_text(
        json.dumps(manifest, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    violations = _hard_check(snap, tmp_path)
    assert any(v.where.startswith("jump:BTC-USDT:") for v in violations)

    manifest["provenance"]["corporate_actions"] = [
        {
            "cmc_symbol": "BTC",
            "kind": "record_only",
            "last_pre_date": "2018-01-01",
            "reference_date": "",
            "kept_pair": "",
            "spun_off_pair": "",
            "note": "documented jump",
        }
    ]
    (snap / "manifest.json").write_text(
        json.dumps(manifest, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    # Jump matched; other cache/recompute issues may remain — jump must be gone.
    violations2 = _hard_check(snap, tmp_path)
    assert not any(v.where.startswith("jump:BTC-USDT:") for v in violations2)

def test_audit_prints_corporate_action_mixed_bars(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    snap = _clean_snapshot(tmp_path)
    manifest = json.loads((snap / "manifest.json").read_text(encoding="utf-8"))
    manifest["provenance"]["corporate_action_mixed_bars"] = [
        {
            "code": "BCH-USDT",
            "cmc_symbol": "BCH",
            "date": "2020-11-15",
            "reason": "corporate_action_mixed_bar",
        }
    ]
    (snap / "manifest.json").write_text(
        json.dumps(manifest, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    frame_rows = [
        ("2018-01-01", 10.0, 11.0, 9.0, 10.5, 100.0),
        ("2018-01-02", 10.5, 12.0, 10.0, 11.0, 110.0),
        ("2018-01-03", 11.0, 11.5, 10.5, 11.2, 120.0),
        ("2018-01-05", 11.2, 13.0, 11.0, 12.0, 130.0),
    ]
    cache = tmp_path / "cache"
    _seed_btc_cache_matching_frame(cache, frame_rows)
    universe, smap = _tiny_btc_maps(tmp_path)
    assert (
        sa.main(
            [
                "audit",
                "--snapshot",
                str(snap),
                "--cache-dir",
                str(cache),
                "--symbol-map",
                str(smap),
                "--universe",
                str(universe),
            ]
        )
        == 0
    )
    out = capsys.readouterr().out
    assert "--- corporate_action_mixed_bars ---" in out
    assert "corporate_action_mixed_bar" in out
    assert "2020-11-15" in out


def test_halts_checksum_mismatch_exit_2(tmp_path: Path) -> None:
    cache_root = tmp_path / "binance_cache"
    btc_key = "data/spot/monthly/klines/BTCUSDT/1h/BTCUSDT-1h-2018-01.zip"
    eth_key = "data/spot/monthly/klines/ETHUSDT/1h/ETHUSDT-1h-2018-01.zip"
    good = _hourly_zip_bytes([(2018, 1, 1, h) for h in range(24)])

    def fetch(url: str) -> bytes:
        if "prefix=" in url and "BTCUSDT" in url and "1h" in url:
            return _s3_list_xml([btc_key])
        if "prefix=" in url and "ETHUSDT" in url and "1h" in url:
            return _s3_list_xml([eth_key])
        if url.endswith(".CHECKSUM"):
            return f"{'0' * 64}  {Path(url).name.removesuffix('.CHECKSUM')}\n".encode()
        if url.endswith(".zip"):
            return good
        raise AssertionError(f"unexpected url: {url}")

    code = sa.run_halts(
        policy=_halts_policy(),
        cache_dir=cache_root,
        fetch_bytes=fetch,
    )
    assert code == 2


def test_hard_check_missing_provenance_fail_closed(tmp_path: Path) -> None:
    snap = _clean_snapshot(tmp_path)
    manifest = json.loads((snap / "manifest.json").read_text(encoding="utf-8"))
    del manifest["provenance"]["seams"]
    (snap / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    violations = _hard_check(snap, tmp_path)
    assert any("missing seams" in v.message for v in violations)


def test_hard_check_non_numeric_seam_ratio_fail_closed(tmp_path: Path) -> None:
    snap = _clean_snapshot(tmp_path)
    manifest = json.loads((snap / "manifest.json").read_text(encoding="utf-8"))
    manifest["provenance"]["seams"] = [
        {
            "date": "2018-01-02",
            "previous_date": "2018-01-01",
            "previous_pair": "BTCUSDT",
            "new_pair": "BTCUSDT",
            "previous_close": 10.0,
            "new_open": 10.0,
            "ratio": "not-a-number",
        }
    ]
    (snap / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    violations = _hard_check(snap, tmp_path)
    assert any("ratio not numeric" in v.message for v in violations)


def test_hard_check_unexplained_gap(tmp_path: Path) -> None:
    snap = _clean_snapshot(tmp_path)
    frame_rows = [
        ("2018-01-01", 10.0, 11.0, 9.0, 10.5, 100.0),
        ("2018-01-02", 10.5, 12.0, 10.0, 11.0, 110.0),
        ("2018-01-03", 11.0, 11.5, 10.5, 11.2, 120.0),
        ("2018-01-05", 11.2, 13.0, 11.0, 12.0, 130.0),
    ]
    cache = tmp_path / "cache"
    # Include the gap day in cache so the gap is unexplained.
    _seed_btc_cache_matching_frame(
        cache,
        frame_rows
        + [("2018-01-04", 11.1, 11.2, 11.0, 11.15, 1.0)],
    )
    violations = _hard_check(snap, tmp_path, cache=cache)
    assert any("unexplained gap" in v.message for v in violations)


def test_hard_check_close_recompute_mismatch(tmp_path: Path) -> None:
    snap = _clean_snapshot(tmp_path)
    frame_rows = [
        ("2018-01-01", 10.0, 11.0, 9.0, 10.5, 100.0),
        ("2018-01-02", 10.5, 12.0, 10.0, 11.0, 110.0),
        ("2018-01-03", 11.0, 11.5, 10.5, 11.2, 120.0),
        ("2018-01-05", 11.2, 13.0, 11.0, 12.0, 130.0),
    ]
    cache = tmp_path / "cache"
    # Cache close differs on 2018-01-02.
    altered = list(frame_rows)
    altered[1] = ("2018-01-02", 10.5, 12.0, 10.0, 99.0, 110.0)
    _seed_btc_cache_matching_frame(cache, altered)
    violations = _hard_check(snap, tmp_path, cache=cache)
    assert any("close mismatch" in v.message for v in violations)


def test_hard_check_benchmark_non_positive(tmp_path: Path) -> None:
    snap = _clean_snapshot(tmp_path)
    bad = _write_benchmark(
        snap / "benchmark_prices.csv",
        [("2018-01-01", 0.0, 10.5)],
    )
    manifest = json.loads((snap / "manifest.json").read_text(encoding="utf-8"))
    manifest["benchmark_input"]["sha256"] = hashlib.sha256(bad).hexdigest()
    (snap / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    violations = _hard_check(snap, tmp_path)
    assert any("open not finite/>0" in v.message for v in violations)


def test_hard_check_empty_frame(tmp_path: Path) -> None:
    snap = _clean_snapshot(tmp_path)
    raw = _write_frame(snap / "frames" / "BTC-USDT.csv", [])
    manifest = json.loads((snap / "manifest.json").read_text(encoding="utf-8"))
    manifest["frames"]["BTC-USDT"]["sha256"] = hashlib.sha256(raw).hexdigest()
    manifest["frames"]["BTC-USDT"]["rows"] = 0
    (snap / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    violations = _hard_check(snap, tmp_path)
    assert any(v.message == "empty frame" for v in violations)


def test_hard_check_invalid_calendar_date(tmp_path: Path) -> None:
    snap = _clean_snapshot(tmp_path)
    text = "date,open,high,low,close,volume\n2018-02-30,10.0,11.0,9.0,10.0,1.0\n"
    raw = text.encode("utf-8")
    (snap / "frames" / "BTC-USDT.csv").write_bytes(raw)
    manifest = json.loads((snap / "manifest.json").read_text(encoding="utf-8"))
    manifest["frames"]["BTC-USDT"]["sha256"] = hashlib.sha256(raw).hexdigest()
    manifest["frames"]["BTC-USDT"]["rows"] = 1
    (snap / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    violations = _hard_check(snap, tmp_path)
    assert any("invalid calendar date" in v.message for v in violations)


def test_cross_check_divides_out_spin_off_factor(tmp_path: Path) -> None:
    snap = _clean_snapshot(tmp_path)
    rows = [
        ("2018-01-01", 10.0, 11.0, 9.0, 10.0, 1.0),
        ("2018-01-02", 20.0, 21.0, 19.0, 20.0, 1.0),  # adjusted by factor 2
    ]
    raw = _write_frame(snap / "frames" / "BTC-USDT.csv", rows)
    bench = _write_benchmark(
        snap / "benchmark_prices.csv",
        [(d, o, c) for d, o, _h, _l, c, _v in rows],
    )
    manifest = json.loads((snap / "manifest.json").read_text(encoding="utf-8"))
    manifest["frames"]["BTC-USDT"] = {
        "path": "frames/BTC-USDT.csv",
        "sha256": hashlib.sha256(raw).hexdigest(),
        "rows": 2,
    }
    manifest["benchmark_input"]["sha256"] = hashlib.sha256(bench).hexdigest()
    manifest["provenance"]["corporate_actions"] = [
        {
            "cmc_symbol": "BTC",
            "kind": "spin_off",
            "last_pre_date": "2018-01-01",
            "reference_date": "2018-01-02",
            "kept_pair": "BTCUSDT",
            "spun_off_pair": "FAKEUSDT",
            "kept_open": 10.0,
            "spun_off_open": 10.0,
            "factor": "2.0",
            "note": "test",
        }
    ]
    manifest["provenance"]["source_segments"]["BTC-USDT"] = [
        {
            "pair": "BTCUSDT",
            "converted": False,
            "first_date": "2018-01-01",
            "last_date": "2018-01-02",
        }
    ]
    manifest["provenance"]["gaps"] = {"BTC-USDT": []}
    (snap / "manifest.json").write_text(
        json.dumps(manifest, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    instids = tmp_path / "okx_instids.csv"
    instids.write_text(
        "cmc_symbol,okx_inst_id,evidence\nBTC,BTC-USDT,test\n",
        encoding="utf-8",
    )

    def fake_fetch(url: str) -> dict:  # noqa: ARG001
        return {
            "code": "0",
            "data": [
                ["1514851200000", "10", "11", "9", "10.0", "0", "0", "0", "1"],
                ["1514764800000", "10", "11", "9", "10.0", "0", "0", "0", "1"],
            ],
        }

    code = sa.run_cross_check(
        snap,
        policy=_policy(),
        okx_instids_path=instids,
        fetch_json=fake_fetch,
        throttle=sa._OkxHistoryThrottle(sleeper=lambda _s: None),
    )
    assert code == 0


def test_hard_check_factor_recompute_mismatch(tmp_path: Path) -> None:
    snap = _clean_snapshot(tmp_path)
    frame_rows = [
        ("2018-01-01", 10.0, 11.0, 9.0, 10.0, 1.0),
        ("2018-01-02", 20.0, 21.0, 19.0, 20.0, 1.0),
    ]
    raw = _write_frame(snap / "frames" / "BTC-USDT.csv", frame_rows)
    bench = _write_benchmark(
        snap / "benchmark_prices.csv",
        [(d, o, c) for d, o, _h, _l, c, _v in frame_rows],
    )
    cache = tmp_path / "cache"
    _seed_btc_cache_matching_frame(
        cache,
        [
            ("2018-01-01", 10.0, 11.0, 9.0, 10.0, 1.0),
            ("2018-01-02", 10.0, 11.0, 9.0, 10.0, 1.0),
        ],
    )
    # Spun pair opens on reference day.
    spun_line_ot = _ms(2018, 1, 2)
    spun_line = (
        f"{spun_line_ot},5.0,5.0,5.0,5.0,1.0,{spun_line_ot + 86400000 - 1},"
        f"1.0,10,0.5,0.5,0"
    )
    spun_key = _write_month_zip(cache, "FAKEUSDT", 2018, 1, [spun_line])
    prior = _write_month_zip(cache, "FAKEUSDT", 2017, 12, [_bar_line(2017, 12, 1)])
    _save_listing(cache, "FAKEUSDT", [prior, spun_key])
    manifest = json.loads((snap / "manifest.json").read_text(encoding="utf-8"))
    manifest["frames"]["BTC-USDT"] = {
        "path": "frames/BTC-USDT.csv",
        "sha256": hashlib.sha256(raw).hexdigest(),
        "rows": 2,
    }
    manifest["benchmark_input"]["sha256"] = hashlib.sha256(bench).hexdigest()
    manifest["provenance"]["gaps"] = {"BTC-USDT": []}
    manifest["provenance"]["source_segments"]["BTC-USDT"] = [
        {
            "pair": "BTCUSDT",
            "converted": False,
            "first_date": "2018-01-01",
            "last_date": "2018-01-02",
        }
    ]
    manifest["provenance"]["source_pairs"] = ["BTCUSDT", "FAKEUSDT"]
    manifest["provenance"]["corporate_actions"] = [
        {
            "cmc_symbol": "BTC",
            "kind": "spin_off",
            "last_pre_date": "2018-01-01",
            "reference_date": "2018-01-02",
            "kept_pair": "BTCUSDT",
            "spun_off_pair": "FAKEUSDT",
            "kept_open": 10.0,
            "spun_off_open": 5.0,
            "factor": "9.0",  # wrong; cache implies (10+5)/10 = 1.5
            "note": "bad factor",
        }
    ]
    (snap / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    violations = _hard_check(snap, tmp_path, cache=cache)
    assert any("factor mismatch" in v.message for v in violations)


def test_hard_check_two_spin_offs_uses_builder_float_order(tmp_path: Path) -> None:
    """(raw*f1)*f2 must match audit; x*(f1*f2) differs for these floats."""
    f1 = 1.505974422599733
    f2 = 1.0994761846753565
    builder_day2 = 0.1 * f1
    builder_day3 = (0.1 * f1) * f2
    assert builder_day3 != 0.1 * (f1 * f2)

    snap = _clean_snapshot(tmp_path)
    rows = [
        ("2018-01-01", 0.1, 0.1, 0.1, 0.1, 1.0),
        ("2018-01-02", builder_day2, builder_day2, builder_day2, builder_day2, 1.0),
        ("2018-01-03", builder_day3, builder_day3, builder_day3, builder_day3, 1.0),
    ]
    raw = _write_frame(snap / "frames" / "BTC-USDT.csv", rows)
    bench = _write_benchmark(
        snap / "benchmark_prices.csv",
        [(d, o, c) for d, o, _h, _l, c, _v in rows],
    )
    cache = tmp_path / "cache"
    _seed_btc_cache_matching_frame(
        cache,
        [
            ("2018-01-01", 0.1, 0.1, 0.1, 0.1, 1.0),
            ("2018-01-02", 0.1, 0.1, 0.1, 0.1, 1.0),
            ("2018-01-03", 0.1, 0.1, 0.1, 0.1, 1.0),
        ],
    )
    for pair, open_v, day_tuple in [
        ("SP1USDT", 0.0505974422599733, (2018, 1, 2)),
        ("SP2USDT", 0.00994761846753565, (2018, 1, 3)),
    ]:
        y, m, d = day_tuple
        ot = _ms(y, m, d)
        line = (
            f"{ot},{open_v},{open_v},{open_v},{open_v},1.0,"
            f"{ot + 86400000 - 1},1.0,10,0.5,0.5,0"
        )
        key = _write_month_zip(cache, pair, 2018, 1, [line])
        prior = _write_month_zip(cache, pair, 2017, 12, [_bar_line(2017, 12, 1)])
        _save_listing(cache, pair, [prior, key])

    actions = [
        {
            "cmc_symbol": "BTC",
            "kind": "spin_off",
            "last_pre_date": "2018-01-01",
            "reference_date": "2018-01-02",
            "kept_pair": "BTCUSDT",
            "spun_off_pair": "SP1USDT",
            "kept_open": 0.1,
            "spun_off_open": 0.0505974422599733,
            "factor": repr(f1),
            "note": "first",
        },
        {
            "cmc_symbol": "BTC",
            "kind": "spin_off",
            "last_pre_date": "2018-01-02",
            "reference_date": "2018-01-03",
            "kept_pair": "BTCUSDT",
            "spun_off_pair": "SP2USDT",
            "kept_open": 0.1,
            "spun_off_open": 0.00994761846753565,
            "factor": repr(f2),
            "note": "second",
        },
    ]
    manifest = json.loads((snap / "manifest.json").read_text(encoding="utf-8"))
    manifest["frames"]["BTC-USDT"] = {
        "path": "frames/BTC-USDT.csv",
        "sha256": hashlib.sha256(raw).hexdigest(),
        "rows": 3,
    }
    manifest["benchmark_input"]["sha256"] = hashlib.sha256(bench).hexdigest()
    manifest["provenance"]["gaps"] = {"BTC-USDT": []}
    manifest["provenance"]["source_pairs"] = ["BTCUSDT", "SP1USDT", "SP2USDT"]
    manifest["provenance"]["source_segments"]["BTC-USDT"] = [
        {
            "pair": "BTCUSDT",
            "converted": False,
            "first_date": "2018-01-01",
            "last_date": "2018-01-03",
        }
    ]
    manifest["provenance"]["corporate_actions"] = actions
    (snap / "manifest.json").write_text(
        json.dumps(manifest, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    violations = _hard_check(snap, tmp_path, cache=cache)
    close_msgs = [v.message for v in violations if "close mismatch" in v.message]
    assert close_msgs == [], close_msgs
    assert sa._apply_spin_off_factors(0.1, actions, "2018-01-03") == builder_day3
    assert 0.1 * (f1 * f2) != builder_day3
