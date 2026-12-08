"""Draft a SignalEngine from idea.md via ChatLLM (no tools), then allowlist-check it."""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from src.config.accessor import get_env_config
from src.product.tool_policy import ToolPolicy
from src.providers.chat import ChatLLM

from lab.screening.preflight import preflight_strategy
from lab.screening.run import validate_idea

_REPO_ROOT = Path(__file__).resolve().parents[2]
_SYSTEM_PROMPT_PATH = Path(__file__).resolve().parent / "prompts" / "draft_system.md"
_CODE_FENCE_RE = re.compile(r"```(?:python|py)\s*\n(.*?)```", re.IGNORECASE | re.DOTALL)
_MAX_RETRIES = 2


def _strategies_dir() -> Path:
    return _REPO_ROOT / "lab" / "strategies"


def _idea_dir(idea: str) -> Path:
    return _strategies_dir() / idea


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _load_system_prompt() -> str:
    if not _SYSTEM_PROMPT_PATH.is_file():
        raise FileNotFoundError(f"missing system prompt: {_SYSTEM_PROMPT_PATH}")
    return _SYSTEM_PROMPT_PATH.read_text(encoding="utf-8")


def extract_python_block(text: str) -> str:
    """Extract the single ```python``` fence from a model reply."""
    matches = list(_CODE_FENCE_RE.finditer(text or ""))
    if len(matches) != 1:
        raise ValueError(
            f"expected exactly one python code block, found {len(matches)}"
        )
    code = matches[0].group(1).strip("\n")
    if not code.strip():
        raise ValueError("python code block is empty")
    return code + "\n"


def _append_log(path: Path, entry: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(entry, ensure_ascii=False) + "\n")


def _utc_now() -> str:
    return (
        datetime.now(timezone.utc)
        .replace(microsecond=0)
        .isoformat()
        .replace("+00:00", "Z")
    )


def _usage_as_dict(usage: Any) -> dict[str, Any] | None:
    if usage is None:
        return None
    if isinstance(usage, dict):
        return dict(usage)
    try:
        return dict(usage)
    except (TypeError, ValueError):
        return {"repr": repr(usage)}


def draft_strategy(
    idea: str,
    *,
    force: bool = False,
    chat_factory: Any | None = None,
) -> Path:
    """Draft signal_engine.py for an idea. Returns the written path."""
    idea = validate_idea(idea)
    idea_path = _idea_dir(idea) / "idea.md"
    if not idea_path.is_file():
        raise ValueError(f"idea.md not found: {idea_path}")
    out_path = _idea_dir(idea) / "signal_engine.py"
    if out_path.exists() and not force:
        raise ValueError(
            f"refusing to overwrite existing strategy without --force: {out_path}"
        )

    system_prompt = _load_system_prompt()
    idea_text = idea_path.read_text(encoding="utf-8")
    system_sha = _sha256_text(system_prompt)
    idea_sha = _sha256_text(idea_text)
    log_path = _idea_dir(idea) / "draft_log.jsonl"

    messages: list[dict[str, str]] = [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": idea_text},
    ]

    factory = chat_factory or (
        lambda: ChatLLM(policy=ToolPolicy.from_config(get_env_config()))
    )
    llm = factory()
    model_name = getattr(llm, "model_name", None) or ""

    max_attempts = 1 + _MAX_RETRIES
    last_error = "draft failed"
    for attempt in range(1, max_attempts + 1):
        response = llm.chat(messages, tools=None)
        raw = response.content or ""
        usage = _usage_as_dict(getattr(response, "usage_metadata", None))
        outcome = "error"
        try:
            source = extract_python_block(raw)
            # Keep retry behaviour: failure messages go back to the LLM.
            preflight_strategy(source)
            outcome = "success"
            _append_log(
                log_path,
                {
                    "timestamp_utc": _utc_now(),
                    "model": model_name,
                    "attempt": attempt,
                    "system_prompt_sha256": system_sha,
                    "idea_md_sha256": idea_sha,
                    "response_text": raw,
                    "usage_metadata": usage,
                    "outcome": outcome,
                },
            )
            out_path.parent.mkdir(parents=True, exist_ok=True)
            out_path.write_text(source, encoding="utf-8")
            return out_path
        except Exception as exc:  # noqa: BLE001 — feed error text back to the model
            last_error = f"{type(exc).__name__}: {exc}"
            _append_log(
                log_path,
                {
                    "timestamp_utc": _utc_now(),
                    "model": model_name,
                    "attempt": attempt,
                    "system_prompt_sha256": system_sha,
                    "idea_md_sha256": idea_sha,
                    "response_text": raw,
                    "usage_metadata": usage,
                    "outcome": outcome,
                    "error": last_error,
                },
            )
            if attempt >= max_attempts:
                break
            # Retry payload: error text only — never market data or metrics.
            messages = [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": idea_text},
                {"role": "assistant", "content": raw},
                {
                    "role": "user",
                    "content": (
                        f"{last_error}\n"
                        "Please reply with a corrected full signal_engine.py "
                        "inside exactly one ```python code block and nothing else."
                    ),
                },
            ]

    raise RuntimeError(last_error)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m lab.screening.draft",
        description="Draft SignalEngine from lab/strategies/<idea>/idea.md via ChatLLM.",
    )
    parser.add_argument("--idea", required=True, help="Idea slug: [a-z0-9-]+")
    parser.add_argument(
        "--force",
        action="store_true",
        help="Overwrite lab/strategies/<idea>/signal_engine.py if it exists",
    )
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        code = exc.code if isinstance(exc.code, int) else 2
        return 2 if code else 0

    try:
        validate_idea(args.idea)
        path = draft_strategy(args.idea, force=args.force)
    except ValueError as exc:
        print(json.dumps({"error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 2
    except Exception as exc:  # noqa: BLE001
        print(json.dumps({"error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 1

    print(str(path))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
