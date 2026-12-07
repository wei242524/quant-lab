"""Screening-zone policy: single source of truth for gate thresholds."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime


@dataclass(frozen=True)
class ScreeningPolicy:
    """Hard constraints that a screening-zone run must satisfy."""

    # A bar is allowed only if its close time is <= cutoff_utc.
    cutoff_utc: datetime = datetime(2023, 1, 1, 0, 0, 0)
    fee_per_side: float = 0.005
    slippage: float = 0.0
    benchmark: str = "BTC-USDT"
    allow_short: bool = False
    position_tolerance: float = 1e-9
    price_rel_tolerance: float = 1e-9
    # Whitelist of fill reasons the gate knows how to validate.
    accepted_fill_reasons: tuple[str, ...] = ("signal", "end_of_backtest")


SCREENING = ScreeningPolicy()
