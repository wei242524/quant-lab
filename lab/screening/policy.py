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
    # Must match the engine config key ``position_adjustment`` (hold|rebalance).
    # Screening requires hold: same-direction resizes are dropped, not rebalanced.
    position_adjustment: str = "hold"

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
    # Ideas classified as pipeline tests (grow only by commit).
    test_ideas: tuple[str, ...] = (
        "ma-cross",
        "unlabeled",
        "pipeline-rotation",
        "pipeline-rotation-ada",
    )
    # Ideas allowed to lack lab_meta "kind" (fixed forever; pre-kind records).
    legacy_ideas_without_kind: tuple[str, ...] = ("ma-cross", "unlabeled")
    # PASS iff gate passes AND strategy Sharpe > benchmark Sharpe
    # AND round_trips >= min_round_trips; else REJECT (or VOID on gate/errors).


SCREENING = ScreeningPolicy()


def resolve_idea(raw: object) -> str:
    """Normalize a lab_meta idea value to a slug, or raise on malformed types.

    ``None`` / missing (caller passes ``None``) and blank strings become
    ``"unlabeled"``. Non-string values fail closed with ``ValueError``.
    """
    if raw is None:
        return "unlabeled"
    if isinstance(raw, str):
        stripped = raw.strip()
        if not stripped:
            return "unlabeled"
        return stripped
    raise ValueError(f"invalid idea value (expected str or None): {raw!r}")


def idea_kind(idea: object, policy: ScreeningPolicy = SCREENING) -> str:
    """Return "research" or "test" for an idea slug (no prefix rules)."""
    return "test" if resolve_idea(idea) in policy.test_ideas else "research"
