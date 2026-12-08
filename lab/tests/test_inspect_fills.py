"""Tests for lab.screening.inspect_fills (synthetic fills only; no backtest)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from lab.screening.inspect_fills import inspect_fills, main


def _write_fills(run_dir: Path, fills: list[dict]) -> Path:
    artifacts = run_dir / "artifacts"
    artifacts.mkdir(parents=True, exist_ok=True)
    path = artifacts / "fills.jsonl"
    path.write_text(
        "".join(json.dumps(fill) + "\n" for fill in fills),
        encoding="utf-8",
    )
    return path


def _fill(
    symbol: str,
    *,
    qty: float,
    ts: str,
    action: str,
    reason: str = "signal",
) -> dict:
    return {
        "symbol": symbol,
        "timestamp": ts,
        "bar_idx": 0,
        "action": action,
        "signed_quantity": qty,
        "notional": abs(qty) * 100.0,
        "execution_price": 100.0,
        "fee": 0.0,
        "margin": abs(qty) * 100.0,
        "reason": reason,
        "holding_bars": None,
    }


def test_clean_rotation_passes(tmp_path: Path) -> None:
    run_dir = tmp_path / "run"
    _write_fills(
        run_dir,
        [
            _fill("AAA-USDT", qty=1.0, ts="2020-01-06T00:00:00", action="open"),
            _fill("BBB-USDT", qty=2.0, ts="2020-01-06T00:00:00", action="open"),
            _fill("AAA-USDT", qty=-1.0, ts="2020-01-13T00:00:00", action="close"),
            _fill("CCC-USDT", qty=1.5, ts="2020-01-13T00:00:00", action="open"),
            _fill("BBB-USDT", qty=-2.0, ts="2020-01-20T00:00:00", action="close"),
            _fill("CCC-USDT", qty=-1.5, ts="2020-01-20T00:00:00", action="close"),
        ],
    )
    result = inspect_fills(run_dir, max_holdings=2)
    assert result.ok is True
    assert result.max_holdings == 2
    assert result.partial_resizes == []
    assert result.reason_counts == {"signal": 6}
    assert result.action_counts == {"close": 3, "open": 3}
    assert result.first_fill_date_by_symbol == {
        "AAA-USDT": "2020-01-06T00:00:00",
        "BBB-USDT": "2020-01-06T00:00:00",
        "CCC-USDT": "2020-01-13T00:00:00",
    }
    assert main([str(run_dir), "--max-holdings", "2"]) == 0


def test_three_symbols_held_with_n2_fails(tmp_path: Path) -> None:
    run_dir = tmp_path / "run"
    _write_fills(
        run_dir,
        [
            _fill("AAA-USDT", qty=1.0, ts="2020-01-06T00:00:00", action="open"),
            _fill("BBB-USDT", qty=1.0, ts="2020-01-06T00:00:00", action="open"),
            _fill("CCC-USDT", qty=1.0, ts="2020-01-07T00:00:00", action="open"),
        ],
    )
    result = inspect_fills(run_dir, max_holdings=2)
    assert result.ok is False
    assert result.max_holdings == 3
    assert result.partial_resizes == []
    assert main([str(run_dir), "--max-holdings", "2"]) == 1


def test_partial_reduce_fails(tmp_path: Path) -> None:
    run_dir = tmp_path / "run"
    _write_fills(
        run_dir,
        [
            _fill("AAA-USDT", qty=10.0, ts="2020-01-06T00:00:00", action="open"),
            _fill(
                "AAA-USDT",
                qty=-3.0,
                ts="2020-01-07T00:00:00",
                action="reduce",
                reason="target_rebalance",
            ),
        ],
    )
    result = inspect_fills(run_dir, max_holdings=1)
    assert result.ok is False
    assert result.max_holdings == 1
    assert len(result.partial_resizes) == 1
    partial = result.partial_resizes[0]
    assert partial["symbol"] == "AAA-USDT"
    assert partial["position_before"] == pytest.approx(10.0)
    assert partial["position_after"] == pytest.approx(7.0)
    assert main([str(run_dir), "--max-holdings", "1"]) == 1
