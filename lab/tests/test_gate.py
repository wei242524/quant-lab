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
    fill_price: float | None = None,
    fill_timestamp: datetime | None = None,
    fill_reason: str | None = "signal",
    fill_action: str = "open",
    ohlcv_close: float | None = None,
    include_slippage_key: bool = True,
    omit_fill_reason: bool = False,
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
        "source": "okx",
    }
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
        if benchmark_kind != "external":
            metrics.pop("benchmark_ticker", None)
            metrics["benchmark_label"] = f"equal-weight basket ({benchmark_ticker})"
        pd.DataFrame([metrics]).to_csv(artifacts / "metrics.csv", index=False)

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
