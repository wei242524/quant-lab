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
            "corporate_actions": [],
        },
    }
    (snap / "manifest.json").write_text(
        json.dumps(manifest, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    return snap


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
    violations = sa.hard_check_snapshot(snap, policy=_policy())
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
    violations = sa.hard_check_snapshot(snap, policy=_policy())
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
    violations = sa.hard_check_snapshot(snap, policy=_policy())
    msgs = " ".join(f"{v.where}:{v.message}" for v in violations)
    assert "duplicate dates" in msgs
    assert "out of policy range" in msgs


def test_hard_check_sha256_and_row_count(tmp_path: Path) -> None:
    snap = _clean_snapshot(tmp_path)
    manifest = json.loads((snap / "manifest.json").read_text(encoding="utf-8"))
    manifest["frames"]["BTC-USDT"]["sha256"] = "0" * 64
    manifest["frames"]["BTC-USDT"]["rows"] = 999
    (snap / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    violations = sa.hard_check_snapshot(snap, policy=_policy())
    assert any("sha256 mismatch" in v.message for v in violations)
    assert any("row count mismatch" in v.message for v in violations)


def test_clean_snapshot_audit_exit_0(tmp_path: Path) -> None:
    snap = _clean_snapshot(tmp_path)
    cache = tmp_path / "empty_cache"
    cache.mkdir()
    code = sa.main(
        ["audit", "--snapshot", str(snap), "--cache-dir", str(cache)]
    )
    assert code == 0
    assert sa.hard_check_snapshot(snap, policy=_policy()) == []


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
    # Autouse fixture already makes fetch raise; audit must still succeed.
    # Point early-ended at an empty cache so soft report stays offline-local.
    cache = tmp_path / "empty_cache"
    cache.mkdir()
    assert (
        sa.main(["audit", "--snapshot", str(snap), "--cache-dir", str(cache)])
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

    # Unit-level compare for BCH skip
    snap_c = {"2018-01-01": 10.0, "2018-01-02": 10.0, "2018-01-03": 20.0}
    okx_c = {"2018-01-01": 10.0, "2018-01-02": 10.0, "2018-01-03": 10.0}
    overlap, med, mx, flagged = sa.compare_code_closes(
        snap_c, okx_c, skip_from="2018-01-03"
    )
    assert overlap == 2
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
