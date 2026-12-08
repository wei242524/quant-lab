"""Per-idea trial fingerprinting and config-cap enforcement (fail closed)."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

from lab.screening.policy import SCREENING, ScreeningPolicy


class TrialRefused(ValueError):
    """Raised when a new screening trial must not be created."""


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def config_fingerprint(strategy_sha256: str, codes: list[str]) -> str:
    """Hash strategy content id plus the sorted code list."""
    body = f"{strategy_sha256}\n" + "\n".join(sorted(codes))
    return _sha256_text(body)


def _fingerprint_from_meta(meta: dict[str, Any], *, run_dir: Path) -> str:
    """Build a fingerprint from lab_meta fields, or raise with the run dir path."""
    strategy_sha = meta.get("strategy_sha256")
    codes = meta.get("codes")
    if not isinstance(strategy_sha, str) or not strategy_sha:
        raise TrialRefused(
            f"lab_meta.json missing or invalid strategy_sha256 in run dir: {run_dir}"
        )
    if not isinstance(codes, list) or not codes:
        raise TrialRefused(
            f"lab_meta.json missing or invalid codes in run dir: {run_dir}"
        )
    if any(not isinstance(c, str) or not c for c in codes):
        raise TrialRefused(
            f"lab_meta.json missing or invalid codes in run dir: {run_dir}"
        )
    return config_fingerprint(strategy_sha, list(codes))


def collect_idea_fingerprints(
    idea: str,
    runs_dir: Path,
) -> list[str]:
    """Return unique fingerprints for an idea in first-seen order (all run dirs).

    Fail closed: unreadable or non-object lab_meta.json raises. Matching-idea
    metas with missing/invalid strategy_sha256 or codes also raise. Run dirs
    without lab_meta.json are skipped (not lab trials).
    """
    if not runs_dir.is_dir():
        return []
    rows: list[tuple[str, str, str]] = []
    for path in runs_dir.iterdir():
        if not path.is_dir():
            continue
        meta_path = path / "lab_meta.json"
        if not meta_path.is_file():
            continue
        try:
            raw = meta_path.read_text(encoding="utf-8")
            meta = json.loads(raw)
        except (OSError, json.JSONDecodeError) as exc:
            raise TrialRefused(
                f"unreadable or invalid lab_meta.json in run dir: {path}"
            ) from exc
        if not isinstance(meta, dict):
            raise TrialRefused(
                f"lab_meta.json is not a JSON object in run dir: {path}"
            )
        if str(meta.get("idea") or "").strip() != idea:
            continue
        fp = _fingerprint_from_meta(meta, run_dir=path)
        created = str(meta.get("created_at_utc") or "")
        rows.append((created, path.name, fp))
    rows.sort(key=lambda r: (r[0], r[1]))
    ordered: list[str] = []
    seen: set[str] = set()
    for _, _, fp in rows:
        if fp in seen:
            continue
        seen.add(fp)
        ordered.append(fp)
    return ordered


def check_new_trial(
    idea: str,
    strategy_sha256: str,
    codes: list[str],
    runs_dir: Path,
    policy: ScreeningPolicy = SCREENING,
) -> int:
    """Validate records and config cap; return 1-based config index (k of max).

    Raises:
        TrialRefused: Bad lab_meta records, or a new fingerprint when the idea
            already has ``policy.max_configs_per_idea`` distinct fingerprints.
    """
    ordered = collect_idea_fingerprints(idea, runs_dir)
    fingerprint = config_fingerprint(strategy_sha256, list(codes))
    max_configs = policy.max_configs_per_idea
    if fingerprint not in set(ordered) and len(ordered) >= max_configs:
        raise TrialRefused(
            f"config cap reached for idea {idea!r}: "
            f"{len(ordered)}/{max_configs} distinct configs already exist"
        )
    if fingerprint not in ordered:
        ordered = [*ordered, fingerprint]
    return ordered.index(fingerprint) + 1
