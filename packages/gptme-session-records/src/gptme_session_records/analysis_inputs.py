"""Shared read-only inputs for reasoning and prompt analysis."""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable, Iterable, Iterator
from datetime import date, timedelta
from pathlib import Path

from gptme_sessions import discovery
from gptme_sessions.transcript_source import read_transcript_source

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
                excluded["duplicate_files"] += 1
                continue
            seen.add(path)
            source = read_transcript_source(path)
            if not source.rows:
                excluded["empty_files"] += 1
                continue
            name = source.harness
            if harness and name != harness:
                excluded["harness_filtered"] += 1
                continue
            if name not in DISCOVER:
                excluded["unsupported_files"] += 1
                continue
            if source.is_child:
                excluded["child_files"] += 1
                continue
        except (OSError, ValueError, TypeError, AttributeError):
            excluded["unreadable_files"] += 1
            continue
        yield path, source.format, source.active_rows
