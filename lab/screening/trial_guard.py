"""Per-idea trial fingerprinting, kind validation, and config-cap enforcement."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

from lab.screening.policy import SCREENING, ScreeningPolicy, idea_kind, resolve_idea


class TrialRefused(ValueError):
    """Raised when a new screening trial must not be created."""


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def config_fingerprint(strategy_sha256: str, codes: list[str]) -> str:
    """Hash strategy content id plus the sorted code list."""
    body = f"{strategy_sha256}\n" + "\n".join(sorted(codes))
    return _sha256_text(body)


def _resolve_idea_from_meta(meta: dict[str, Any], *, run_dir: Path) -> str:
    """Resolve idea from lab_meta; malformed types become ``TrialRefused``."""
    try:
        return resolve_idea(meta.get("idea"))
    except ValueError as exc:
        raise TrialRefused(
            f"lab_meta.json has invalid idea in run dir: {run_dir}"
        ) from exc


def resolve_kind_label(
    meta: dict[str, Any],
    *,
    run_dir: Path,
    policy: ScreeningPolicy = SCREENING,
) -> str:
    """Resolve record kind; raise ``TrialRefused`` when the record is invalid."""
    if "kind" in meta:
        kind = meta.get("kind")
        if kind not in ("research", "test"):
            raise TrialRefused(
                f"lab_meta.json has invalid kind {kind!r} in run dir: {run_dir}"
            )
        return str(kind)
    idea = _resolve_idea_from_meta(meta, run_dir=run_dir)
    if idea in policy.legacy_ideas_without_kind:
        return "test"
    raise TrialRefused(
        f"lab_meta.json missing kind for non-legacy idea {idea!r} in run dir: {run_dir}"
    )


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
    policy: ScreeningPolicy = SCREENING,
) -> list[str]:
    """Return unique fingerprints for an idea in first-seen order (all run dirs).

    Validates every lab_meta record's kind (fail closed) before collecting.
    Matching-idea metas with missing/invalid strategy_sha256 or codes also
    raise. Kind must match ``idea_kind(idea, policy)`` for this idea's records.
    Run dirs without lab_meta.json are skipped (not lab trials).
    """
    if not runs_dir.is_dir():
        return []
    expected_kind = idea_kind(idea, policy)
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
        record_idea = _resolve_idea_from_meta(meta, run_dir=path)
        record_kind = resolve_kind_label(meta, run_dir=path, policy=policy)
        if record_idea != idea:
            continue
        if record_kind != expected_kind:
            raise TrialRefused(
                f"kind mismatch for idea {idea!r}: record has {record_kind!r}, "
                f"policy expects {expected_kind!r} in run dir: {path}"
            )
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
    """Validate records, kinds, and config cap; return 1-based config index.

    Raises:
        TrialRefused: Bad lab_meta / kind records, kind inconsistency with
            policy, or a new fingerprint when the idea already has
            ``policy.max_configs_per_idea`` distinct fingerprints.
    """
    ordered = collect_idea_fingerprints(idea, runs_dir, policy)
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
