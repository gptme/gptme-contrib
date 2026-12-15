"""Shared read-only inputs for reasoning and prompt analysis."""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable, Iterable, Iterator
from datetime import date, timedelta
from pathlib import Path

from . import discovery
from .signals import detect_format, parse_trajectory

DISCOVER: dict[str, Callable[[date, date], list[Path]]] = {
    "gptme": discovery.discover_gptme_sessions,
    "claude-code": discovery.discover_cc_sessions,
    "codex": discovery.discover_codex_sessions,
    "pi": discovery.discover_pi_sessions,
    "agy": discovery.discover_agy_sessions,
}


def discover_paths(days: int, harness: str | None) -> tuple[Path, ...]:
    today = date.today()
    start = today - timedelta(days=days - 1)
    return tuple(
        p
        for name, discover in DISCOVER.items()
        if not harness or harness == name
        for p in discover(start, today)
    )


def selected_inputs(
    paths: Iterable[Path], harness: str | None, excluded: Counter[str]
) -> Iterator[tuple[Path, str, list[dict]]]:
    """Filter each unique file before collecting any harness-specific counts."""
    seen: set[Path] = set()
    for path in paths:
        try:
            path = (path / "conversation.jsonl" if path.is_dir() else path).resolve()
            if path in seen:
                continue
            seen.add(path)
            rows = parse_trajectory(path)
            if not rows:
                raise ValueError("Empty file")
            fmt = detect_format(rows)
            name = "claude-code" if fmt == "claude_code" else fmt
            if name not in DISCOVER:
                raise ValueError("Unsupported transcript")
            if harness and name != harness:
                excluded["harness_filtered"] += 1
                continue
            if path.parent.name == "subagents" or _is_child(rows[0]):
                excluded["child_files"] += 1
                continue
        except (OSError, ValueError, TypeError, AttributeError):
            excluded["unreadable_files"] += 1
            continue
        yield path, fmt, rows


def _is_child(row: dict) -> bool:
    # Forked Codex transcripts can repeat the entire parent history.
    if not isinstance(row, dict):
        return False
    if row.get("isSidechain"):
        return True
    if row.get("type") != "session_meta":
        return False
    meta = row.get("payload")
    if not isinstance(meta, dict):
        return False
    source = meta.get("source")
    return bool(
        meta.get("parent_thread_id")
        or meta.get("agent_path")
        or (isinstance(source, dict) and "subagent" in source)
        or source == "subagent"
    )
