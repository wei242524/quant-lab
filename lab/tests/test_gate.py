"""Tests for lab.screening.gate against synthetic run directories."""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path

import pandas as pd

from lab.screening.gate import check_run
from lab.screening.policy import SCREENING


def _write_run(
    root: Path,
    *,
    status: str = "success",
    interval: str = "1D",
    slippage: float | None = 0.0,
    extra_config: dict | None = None,
    max_open: datetime = datetime(2022, 12, 31, 0, 0, 0),
    ohlcv_index: pd.DatetimeIndex | None = None,
    ohlcv_open: float = 100.0,
    positions_value: float = 1.0,
    target_value: float = 1.0,
    maker_rate: float = 0.005,
    taker_rate: float = 0.005,
    benchmark_kind: str = "external",
    benchmark_ticker: str = "BTC-USDT",
    write_ohlcv: bool = True,
    write_positions: bool = True,
    write_targets: bool = True,
    write_metrics: bool = True,
    write_fills: bool = True,
    write_equity: bool = True,
    fill_price: float | None = None,
    fill_timestamp: datetime | None = None,
    fill_reason: str | None = "signal",
    fill_action: str = "open",
    ohlcv_close: float | None = None,
    include_slippage_key: bool = True,
    omit_fill_reason: bool = False,
    position_adjustment: str | None = "hold",
    dropped_target_adjustment_count: int | None = 0,
    unfilled_plan_rejections: int | None = 0,
    omit_position_adjustment: bool = False,
    omit_dropped_target_adjustment_count: bool = False,
    equity_last: datetime | None = None,
) -> Path:
    """Build a minimal run directory that passes the screening gate by default."""
    run_dir = root / "run"
    artifacts = run_dir / "artifacts"
    artifacts.mkdir(parents=True)

    (run_dir / "state.json").write_text(
        json.dumps({"status": status}),
        encoding="utf-8",
    )

    config: dict = {
        "interval": interval,
        "codes": ["BTC-USDT"],
        "source": SCREENING.source,
        "frozen_data_manifest": SCREENING.snapshot_manifest,
    }
    if not omit_position_adjustment and position_adjustment is not None:
        config["position_adjustment"] = position_adjustment
    if include_slippage_key and slippage is not None:
        config["slippage"] = slippage
    elif include_slippage_key is False:
        pass
    if extra_config:
        config.update(extra_config)
    (run_dir / "config.json").write_text(json.dumps(config), encoding="utf-8")

    if ohlcv_index is None:
        ohlcv_index = pd.DatetimeIndex(
            [
                datetime(2022, 12, 29, 0, 0, 0),
                datetime(2022, 12, 30, 0, 0, 0),
                max_open,
            ],
            name="trade_date",
        )
    opens = [ohlcv_open - 2.0, ohlcv_open - 1.0, ohlcv_open]
    last_close = ohlcv_open if ohlcv_close is None else ohlcv_close
    closes = [ohlcv_open - 2.0, ohlcv_open - 1.0, last_close]
    ohlcv = pd.DataFrame(
        {
            "open": opens,
            "high": [max(o, c) + 1 for o, c in zip(opens, closes)],
            "low": [min(o, c) - 1 for o, c in zip(opens, closes)],
            "close": closes,
            "volume": [1.0, 1.0, 1.0],
        },
        index=ohlcv_index,
    )
    if write_ohlcv:
        ohlcv.to_csv(artifacts / "ohlcv_BTC-USDT.csv")

    if write_positions:
        pos = pd.DataFrame({"BTC-USDT": [positions_value] * len(ohlcv_index)}, index=ohlcv_index)
        pos.index.name = "timestamp"
        pos.to_csv(artifacts / "positions.csv")
    if write_targets:
        tgt = pd.DataFrame({"BTC-USDT": [target_value] * len(ohlcv_index)}, index=ohlcv_index)
        tgt.index.name = "timestamp"
        tgt.to_csv(artifacts / "target_positions.csv")

    if write_metrics:
        metrics = {
            "total_return": 0.0,
            "crypto_maker_rate": maker_rate,
            "crypto_taker_rate": taker_rate,
            "benchmark_kind": benchmark_kind,
            "benchmark_label": benchmark_ticker,
            "benchmark_ticker": benchmark_ticker,
        }
        if not omit_dropped_target_adjustment_count:
            if dropped_target_adjustment_count is not None:
                metrics["dropped_target_adjustment_count"] = dropped_target_adjustment_count
            if unfilled_plan_rejections is not None:
                metrics["unfilled_plan_rejections"] = unfilled_plan_rejections
        if benchmark_kind != "external":
            metrics.pop("benchmark_ticker", None)
            metrics["benchmark_label"] = f"equal-weight basket ({benchmark_ticker})"
        pd.DataFrame([metrics]).to_csv(artifacts / "metrics.csv", index=False)

    if write_equity:
        eq_idx = pd.DatetimeIndex(list(ohlcv_index), name="timestamp")
        if equity_last is not None:
            values = list(eq_idx[:-1]) + [pd.Timestamp(equity_last)]
            eq_idx = pd.DatetimeIndex(values, name="timestamp")
        n = len(eq_idx)
        equity = pd.DataFrame(
            {
                "equity": [1_000_000.0 + float(i) for i in range(n)],
                "benchmark_equity": [1_000_000.0] * n,
            },
            index=eq_idx,
        )
        equity.to_csv(artifacts / "equity.csv")

    if write_fills:
        ts = fill_timestamp or max_open
        price = ohlcv_open if fill_price is None else fill_price
        ts_out = pd.Timestamp(ts).isoformat()
        fill = {
            "symbol": "BTC-USDT",
            "timestamp": ts_out,
            "bar_idx": 2,
            "action": fill_action,
            "signed_quantity": 1.0,
            "notional": price,
            "execution_price": price,
            "fee": 0.0,
            "margin": price,
            "holding_bars": None,
        }
        if not omit_fill_reason:
            fill["reason"] = fill_reason
        (artifacts / "fills.jsonl").write_text(
            json.dumps(fill) + "\n",
            encoding="utf-8",
        )
    return run_dir


def _write_two_symbol_early_end_run(
    root: Path,
    *,
    early_fill_price: float = 55.0,
    early_fill_timestamp: datetime | None = None,
    early_close_at_last: float = 55.0,
    early_close_earlier_bar: float = 50.0,
    b_fill_price: float | None = None,
    b_fill_reason: str = "signal",
    b_fill_action: str = "open",
    equity_last: datetime | None = None,
) -> Path:
    """Two symbols: A ends early; B spans to unified_last."""
    run_dir = root / "run"
    artifacts = run_dir / "artifacts"
    artifacts.mkdir(parents=True)
    unified = datetime(2022, 12, 31, 0, 0, 0)
    a_last = datetime(2022, 12, 29, 0, 0, 0)
    mid = datetime(2022, 12, 30, 0, 0, 0)

    (run_dir / "state.json").write_text(json.dumps({"status": "success"}), encoding="utf-8")
    (run_dir / "config.json").write_text(
        json.dumps(
            {
                "interval": "1D",
                "codes": ["AAA-USDT", "BBB-USDT"],
                "source": SCREENING.source,
                "frozen_data_manifest": SCREENING.snapshot_manifest,
                "slippage": 0.0,
                "position_adjustment": "hold",
            }
        ),
        encoding="utf-8",
    )

    a_idx = pd.DatetimeIndex(
        [datetime(2022, 12, 28, 0, 0, 0), a_last],
        name="trade_date",
    )
    a_ohlcv = pd.DataFrame(
        {
            "open": [48.0, 52.0],
            "high": [51.0, 56.0],
            "low": [47.0, 51.0],
            "close": [early_close_earlier_bar, early_close_at_last],
            "volume": [1.0, 1.0],
        },
        index=a_idx,
    )
    a_ohlcv.to_csv(artifacts / "ohlcv_AAA-USDT.csv")

    b_idx = pd.DatetimeIndex(
        [datetime(2022, 12, 29, 0, 0, 0), mid, unified],
        name="trade_date",
    )
    b_ohlcv = pd.DataFrame(
        {
            "open": [98.0, 99.0, 100.0],
            "high": [101.0, 102.0, 103.0],
            "low": [97.0, 98.0, 99.0],
            "close": [98.0, 99.0, 101.0],
            "volume": [1.0, 1.0, 1.0],
        },
        index=b_idx,
    )
    b_ohlcv.to_csv(artifacts / "ohlcv_BBB-USDT.csv")

    pos = pd.DataFrame(
        {"AAA-USDT": [1.0, 1.0, 0.0], "BBB-USDT": [0.0, 1.0, 1.0]},
        index=b_idx,
    )
    pos.index.name = "timestamp"
    pos.to_csv(artifacts / "positions.csv")
    pos.to_csv(artifacts / "target_positions.csv")

    pd.DataFrame(
        [
            {
                "total_return": 0.0,
                "crypto_maker_rate": 0.005,
                "crypto_taker_rate": 0.005,
                "benchmark_kind": "external",
                "benchmark_label": "BTC-USDT",
                "benchmark_ticker": "BTC-USDT",
                "dropped_target_adjustment_count": 0,
                "unfilled_plan_rejections": 0,
            }
        ]
    ).to_csv(artifacts / "metrics.csv", index=False)

    eq_end = equity_last if equity_last is not None else unified
    eq_idx = pd.DatetimeIndex(
        [datetime(2022, 12, 29, 0, 0, 0), mid, eq_end],
        name="timestamp",
    )
    pd.DataFrame(
        {"equity": [1e6, 1e6, 1e6], "benchmark_equity": [1e6, 1e6, 1e6]},
        index=eq_idx,
    ).to_csv(artifacts / "equity.csv")

    a_fill_ts = early_fill_timestamp if early_fill_timestamp is not None else unified
    fills = [
        {
            "symbol": "AAA-USDT",
            "timestamp": pd.Timestamp(a_fill_ts).isoformat(),
            "bar_idx": 2,
            "action": "close",
            "signed_quantity": -1.0,
            "notional": early_fill_price,
            "execution_price": early_fill_price,
            "fee": 0.0,
            "margin": early_fill_price,
            "reason": "end_of_backtest",
            "holding_bars": None,
        },
        {
            "symbol": "BBB-USDT",
            "timestamp": pd.Timestamp(unified).isoformat(),
            "bar_idx": 2,
            "action": b_fill_action,
            "signed_quantity": 1.0,
            "notional": 100.0 if b_fill_price is None else b_fill_price,
            "execution_price": 100.0 if b_fill_price is None else b_fill_price,
            "fee": 0.0,
            "margin": 100.0 if b_fill_price is None else b_fill_price,
            "reason": b_fill_reason,
            "holding_bars": None,
        },
    ]
    (artifacts / "fills.jsonl").write_text(
        "\n".join(json.dumps(f) for f in fills) + "\n",
        encoding="utf-8",
    )
    return run_dir


def _codes(result) -> list[str]:
    return [v.code for v in result.violations]


def test_valid_synthetic_run_passes(tmp_path: Path) -> None:
    run_dir = _write_run(tmp_path)
    fill = json.loads((run_dir / "artifacts" / "fills.jsonl").read_text(encoding="utf-8").strip())
    assert fill["reason"] == "signal"
    result = check_run(run_dir)
    assert result.passed is True
    assert result.violations == []


def test_cutoff_equality_passes_and_one_second_later_fails(tmp_path: Path) -> None:
    # 1D bar open at 2022-12-31 00:00:00 closes exactly at cutoff.
    exact = _write_run(
        tmp_path / "exact",
        max_open=datetime(2022, 12, 31, 0, 0, 0),
    )
    assert check_run(exact).passed is True

    late = _write_run(
        tmp_path / "late",
        max_open=datetime(2022, 12, 31, 0, 0, 1),
    )
    result = check_run(late)
    assert result.passed is False
    assert "DATA_CUTOFF" in _codes(result)


def test_tz_aware_index_converted(tmp_path: Path) -> None:
    # UTC 2022-12-31 00:00:00+00:00 becomes naive 2022-12-31; close == cutoff.
    idx = pd.DatetimeIndex(
        [
            pd.Timestamp("2022-12-29T00:00:00Z"),
            pd.Timestamp("2022-12-30T00:00:00Z"),
            pd.Timestamp("2022-12-31T00:00:00Z"),
        ],
        name="trade_date",
    )
    assert idx.tz is not None
    run_dir = _write_run(tmp_path, ohlcv_index=idx, fill_timestamp=idx[-1].to_pydatetime())
    result = check_run(run_dir)
    assert result.passed is True

    # Same wall clock but one hour past cutoff after UTC normalize would fail
    # if we incorrectly kept +01:00 without converting.
    idx_late = pd.DatetimeIndex(
        [
            pd.Timestamp("2022-12-29T00:00:00+00:00"),
            pd.Timestamp("2022-12-30T00:00:00+00:00"),
            pd.Timestamp("2022-12-31T01:00:00+00:00"),
        ],
        name="trade_date",
    )
    late = _write_run(
        tmp_path / "tz_late",
        ohlcv_index=idx_late,
        fill_timestamp=idx_late[-1].to_pydatetime(),
    )
    late_result = check_run(late)
    assert late_result.passed is False
    assert "DATA_CUTOFF" in _codes(late_result)


def test_unknown_interval_fails(tmp_path: Path) -> None:
    run_dir = _write_run(tmp_path, interval="2D")
    result = check_run(run_dir)
    assert result.passed is False
    assert "INTERVAL_UNKNOWN" in _codes(result)


def test_negative_position_fails_tiny_negative_passes(tmp_path: Path) -> None:
    bad = _write_run(tmp_path / "neg", positions_value=-0.01)
    bad_result = check_run(bad)
    assert bad_result.passed is False
    assert "NO_SHORT" in _codes(bad_result)

    ok = _write_run(tmp_path / "tiny", positions_value=-1e-12)
    ok_result = check_run(ok)
    assert ok_result.passed is True


def test_costs_slippage_and_fees(tmp_path: Path) -> None:
    missing = _write_run(tmp_path / "missing_slip", include_slippage_key=False)
    missing_result = check_run(missing)
    assert missing_result.passed is False
    assert "COSTS" in _codes(missing_result)
    assert any("slippage" in v.message for v in missing_result.violations)

    high_slip = _write_run(tmp_path / "slip", slippage=0.0005)
    slip_result = check_run(high_slip)
    assert slip_result.passed is False
    assert "COSTS" in _codes(slip_result)

    low_fee = _write_run(tmp_path / "fee", maker_rate=0.0002, taker_rate=0.0002)
    fee_result = check_run(low_fee)
    assert fee_result.passed is False
    assert "COSTS" in _codes(fee_result)


def test_equal_weight_benchmark_fails(tmp_path: Path) -> None:
    run_dir = _write_run(tmp_path, benchmark_kind="equal_weight")
    result = check_run(run_dir)
    assert result.passed is False
    assert "BENCHMARK" in _codes(result)


def test_failed_status_fails_c1(tmp_path: Path) -> None:
    run_dir = _write_run(tmp_path, status="failed")
    result = check_run(run_dir)
    assert result.passed is False
    assert "RUN_STATUS" in _codes(result)


def test_fill_away_from_open_fails(tmp_path: Path) -> None:
    run_dir = _write_run(tmp_path, fill_price=101.0, ohlcv_open=100.0)
    result = check_run(run_dir)
    assert result.passed is False
    assert "FILL_PRICE" in _codes(result)


def test_missing_artifacts_are_violations_not_exceptions(tmp_path: Path) -> None:
    run_dir = _write_run(
        tmp_path,
        write_ohlcv=False,
        write_positions=False,
        write_targets=False,
        write_metrics=False,
        write_fills=False,
    )
    result = check_run(run_dir)
    assert result.passed is False
    codes = set(_codes(result))
    assert "DATA_CUTOFF" in codes
    assert "NO_SHORT" in codes
    assert "COSTS" in codes or "BENCHMARK" in codes
    assert "FILL_PRICE" in codes
    # Must not raise; GateResult always returned.
    assert isinstance(result.violations, list)


def test_multiple_problems_all_reported(tmp_path: Path) -> None:
    run_dir = _write_run(
        tmp_path,
        status="failed",
        max_open=datetime(2023, 1, 2, 0, 0, 0),
        positions_value=-1.0,
        slippage=0.0005,
        maker_rate=0.0002,
        taker_rate=0.0002,
        benchmark_kind="equal_weight",
        fill_price=999.0,
    )
    result = check_run(run_dir)
    assert result.passed is False
    codes = set(_codes(result))
    assert "RUN_STATUS" in codes
    assert "DATA_CUTOFF" in codes
    assert "NO_SHORT" in codes
    assert "COSTS" in codes
    assert "BENCHMARK" in codes
    assert "FILL_PRICE" in codes


def test_policy_cutoff_matches_screening_constant() -> None:
    assert SCREENING.cutoff_utc == datetime(2023, 1, 1, 0, 0, 0)
    assert SCREENING.fee_per_side == 0.005
    assert SCREENING.slippage == 0.0
    assert SCREENING.benchmark == "BTC-USDT"
    assert SCREENING.allow_short is False
    assert SCREENING.accepted_fill_reasons == ("signal", "end_of_backtest")


def test_end_of_backtest_close_on_last_bar_at_close_passes(tmp_path: Path) -> None:
    run_dir = _write_run(
        tmp_path,
        ohlcv_open=100.0,
        ohlcv_close=105.0,
        fill_price=105.0,
        fill_reason="end_of_backtest",
        fill_action="close",
    )
    result = check_run(run_dir)
    assert result.passed is True
    assert result.violations == []


def test_end_of_backtest_not_on_last_bar_fails(tmp_path: Path) -> None:
    earlier = datetime(2022, 12, 30, 0, 0, 0)
    run_dir = _write_run(
        tmp_path,
        ohlcv_open=100.0,
        ohlcv_close=105.0,
        fill_price=99.0,
        fill_timestamp=earlier,
        fill_reason="end_of_backtest",
        fill_action="close",
    )
    result = check_run(run_dir)
    assert result.passed is False
    assert "FILL_PRICE" in _codes(result)
    assert any("not the last ohlcv bar" in v.message for v in result.violations)


def test_end_of_backtest_priced_at_open_fails(tmp_path: Path) -> None:
    run_dir = _write_run(
        tmp_path,
        ohlcv_open=100.0,
        ohlcv_close=105.0,
        fill_price=100.0,
        fill_reason="end_of_backtest",
        fill_action="close",
    )
    result = check_run(run_dir)
    assert result.passed is False
    assert "FILL_PRICE" in _codes(result)
    assert any("!= close" in v.message for v in result.violations)


def test_end_of_backtest_action_open_fails(tmp_path: Path) -> None:
    run_dir = _write_run(
        tmp_path,
        ohlcv_open=100.0,
        ohlcv_close=105.0,
        fill_price=105.0,
        fill_reason="end_of_backtest",
        fill_action="open",
    )
    result = check_run(run_dir)
    assert result.passed is False
    assert "FILL_PRICE" in _codes(result)
    assert any("action must be 'close'" in v.message for v in result.violations)


def test_unknown_fill_reason_fails(tmp_path: Path) -> None:
    run_dir = _write_run(tmp_path, fill_reason="stop_loss")
    result = check_run(run_dir)
    assert result.passed is False
    assert "FILL_REASON_UNKNOWN" in _codes(result)
    assert any(v.detail.get("reason") == "stop_loss" for v in result.violations)


def test_missing_fill_reason_fails(tmp_path: Path) -> None:
    run_dir = _write_run(tmp_path, omit_fill_reason=True)
    result = check_run(run_dir)
    assert result.passed is False
    assert "FILL_REASON_UNKNOWN" in _codes(result)
    assert any(v.detail.get("reason") is None for v in result.violations)


def test_missing_position_adjustment_voids(tmp_path: Path) -> None:
    run_dir = _write_run(tmp_path, omit_position_adjustment=True)
    result = check_run(run_dir)
    assert result.passed is False
    assert "POSITION_ADJUSTMENT" in _codes(result)


def test_rebalance_position_adjustment_voids(tmp_path: Path) -> None:
    run_dir = _write_run(tmp_path, position_adjustment="rebalance")
    result = check_run(run_dir)
    assert result.passed is False
    assert "POSITION_ADJUSTMENT" in _codes(result)


def test_dropped_target_adjustment_count_one_voids(tmp_path: Path) -> None:
    run_dir = _write_run(tmp_path, dropped_target_adjustment_count=1)
    result = check_run(run_dir)
    assert result.passed is False
    assert "DROPPED_TARGET_ADJUSTMENTS" in _codes(result)


def test_dropped_target_adjustment_count_missing_voids(tmp_path: Path) -> None:
    run_dir = _write_run(tmp_path, omit_dropped_target_adjustment_count=True)
    result = check_run(run_dir)
    assert result.passed is False
    assert "DROPPED_TARGET_ADJUSTMENTS" in _codes(result)


def test_dropped_target_adjustment_count_zero_passes_check(tmp_path: Path) -> None:
    run_dir = _write_run(tmp_path, dropped_target_adjustment_count=0)
    result = check_run(run_dir)
    assert result.passed is True
    assert "DROPPED_TARGET_ADJUSTMENTS" not in _codes(result)


def test_early_end_eob_at_unified_last_with_last_close_passes(tmp_path: Path) -> None:
    run_dir = _write_two_symbol_early_end_run(
        tmp_path,
        early_fill_price=55.0,
        early_close_at_last=55.0,
    )
    result = check_run(run_dir)
    assert result.passed is True
    assert result.violations == []


def test_early_end_eob_wrong_price_voids(tmp_path: Path) -> None:
    # Price matches an earlier bar close (50), not last_c close (55).
    run_dir = _write_two_symbol_early_end_run(
        tmp_path,
        early_fill_price=50.0,
        early_close_at_last=55.0,
        early_close_earlier_bar=50.0,
    )
    result = check_run(run_dir)
    assert result.passed is False
    assert "FILL_PRICE" in _codes(result)
    assert any("early-end" in v.message and "!= last close" in v.message for v in result.violations)


def test_early_end_eob_wrong_timestamp_voids(tmp_path: Path) -> None:
    run_dir = _write_two_symbol_early_end_run(
        tmp_path,
        early_fill_price=55.0,
        early_fill_timestamp=datetime(2022, 12, 29, 0, 0, 0),
    )
    result = check_run(run_dir)
    assert result.passed is False
    assert "FILL_PRICE" in _codes(result)
    assert any("must equal unified_last" in v.message for v in result.violations)


def test_non_early_end_eob_wrong_price_still_voids(tmp_path: Path) -> None:
    # BBB ends with the run; end_of_backtest must use BBB's last close (101), not open.
    run_dir = _write_two_symbol_early_end_run(
        tmp_path,
        early_fill_price=55.0,
        b_fill_reason="end_of_backtest",
        b_fill_action="close",
        b_fill_price=100.0,
    )
    result = check_run(run_dir)
    assert result.passed is False
    assert "FILL_PRICE" in _codes(result)
    assert any(
        v.detail.get("symbol") == "BBB-USDT" and "!= close" in v.message
        for v in result.violations
    )


def test_equity_last_ne_latest_symbol_last_voids(tmp_path: Path) -> None:
    run_dir = _write_two_symbol_early_end_run(
        tmp_path,
        early_fill_price=55.0,
        equity_last=datetime(2022, 12, 30, 0, 0, 0),
    )
    result = check_run(run_dir)
    assert result.passed is False
    assert "FILL_PRICE" in _codes(result)
    assert any("equity curve last timestamp" in v.message for v in result.violations)


def test_data_source_missing_manifest_key_voids(tmp_path: Path) -> None:
    run_dir = _write_run(
        tmp_path,
        extra_config={"frozen_data_manifest": SCREENING.snapshot_manifest},
    )
    config = json.loads((run_dir / "config.json").read_text(encoding="utf-8"))
    del config["frozen_data_manifest"]
    (run_dir / "config.json").write_text(json.dumps(config), encoding="utf-8")
    result = check_run(run_dir)
    assert result.passed is False
    assert "DATA_SOURCE" in _codes(result)
    assert any("missing frozen_data_manifest" in v.message for v in result.violations)


def test_data_source_wrong_path_voids(tmp_path: Path) -> None:
    run_dir = _write_run(
        tmp_path,
        extra_config={"frozen_data_manifest": str(tmp_path / "wrong_manifest.json")},
    )
    result = check_run(run_dir)
    assert result.passed is False
    assert "DATA_SOURCE" in _codes(result)
    assert any("does not equal" in v.message for v in result.violations)


def test_data_source_wrong_sha_voids(tmp_path: Path) -> None:
    from dataclasses import replace

    decoy = tmp_path / "manifest.json"
    decoy.write_text('{"schema_version": 1}\n', encoding="utf-8")
    policy = replace(
        SCREENING,
        snapshot_manifest=str(decoy),
        snapshot_manifest_sha256="0" * 64,
    )
    run_dir = _write_run(
        tmp_path / "sha",
        extra_config={"frozen_data_manifest": str(decoy)},
    )
    result = check_run(run_dir, policy)
    assert result.passed is False
    assert "DATA_SOURCE" in _codes(result)
    assert any("sha256=" in v.message for v in result.violations)
