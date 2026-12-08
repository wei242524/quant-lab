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

    # Deterministic screening-run defaults (stage 2).
    source: str = "okx"
    interval: str = "1D"
    # Daily OKX bars are stamped at the open (16:00 UTC). One calendar day
    # before the cutoff keeps max_open + 1D <= cutoff_utc.
    end_date: str = "2022-12-30"
    default_start_date: str = "2017-10-10"
    default_evaluation_start_date: str = "2018-01-01"
    initial_cash: float = 1_000_000
    min_round_trips: int = 10
    # Max distinct (strategy, codes) fingerprints allowed per idea.
    max_configs_per_idea: int = 3
    # PASS iff gate passes AND strategy Sharpe > benchmark Sharpe
    # AND round_trips >= min_round_trips; else REJECT (or VOID on gate/errors).


SCREENING = ScreeningPolicy()
