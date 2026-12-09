"""Screening-zone policy: single source of truth for gate thresholds."""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path


# Frozen Binance daily snapshot (screening zone). Label ``binance`` is required
# so annualisation stays at 365 bars/year and BTC-USDT routes to CryptoEngine
# (see agent/backtest/metrics.py _TRADING_DAYS["binance"]=365 and
# agent/backtest/runner.py _select_market_engine else→CryptoEngine for crypto).
_DEFAULT_SNAPSHOT_MANIFEST = str(
    Path.home()
    / ".vibe-trading"
    / "runs"
    / "_snapshots"
    / "binance_1d_2017-10-10_2022-12-30"
    / "manifest.json"
)
# Pin of the sealed manifest.json bytes (recomputed only when the snapshot is rebuilt).
_DEFAULT_SNAPSHOT_MANIFEST_SHA256 = (
    "a21c41f7d3a740d0c737bdccc6985e3df48fccb07393aff0b1735a27db810e1f"
)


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
    # ``binance``: CryptoEngine + calc_bars_per_year("1D","binance")==365.
    # Price rows come only from frozen_data_manifest, never the live Binance loader.
    source: str = "binance"
    interval: str = "1D"
    # Binance 1d bars open at 00:00 UTC. The last bar 2022-12-30 closes at
    # 2022-12-31 00:00 UTC, which is before cutoff_utc (2023-01-01).
    end_date: str = "2022-12-30"
    default_start_date: str = "2017-10-10"
    default_evaluation_start_date: str = "2018-01-01"
    snapshot_manifest: str = _DEFAULT_SNAPSHOT_MANIFEST
    snapshot_manifest_sha256: str = _DEFAULT_SNAPSHOT_MANIFEST_SHA256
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


def snapshot_manifest_digest(path: str | Path) -> str:
    """Return the sha256 hex digest of a manifest file's bytes."""
    return hashlib.sha256(Path(path).expanduser().read_bytes()).hexdigest()


def verify_snapshot_manifest(policy: ScreeningPolicy = SCREENING) -> str:
    """Confirm the sealed manifest bytes match the policy pin.

    Returns:
        The verified sha256 hex digest.

    Raises:
        ValueError: Missing file or digest mismatch.
    """
    path = Path(policy.snapshot_manifest).expanduser()
    if not path.is_file():
        raise ValueError(f"snapshot manifest missing: {path}")
    digest = snapshot_manifest_digest(path)
    if digest != policy.snapshot_manifest_sha256:
        raise ValueError(
            f"snapshot manifest sha256 mismatch for {path}: "
            f"got {digest}, expected {policy.snapshot_manifest_sha256}"
        )
    return digest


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
