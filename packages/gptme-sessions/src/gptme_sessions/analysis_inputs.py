"""Shared read-only inputs for reasoning and prompt analysis."""

from __future__ import annotations

import json
from collections.abc import Callable
from datetime import date, timedelta
from pathlib import Path

from . import discovery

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


def is_child(path: Path) -> bool:
    # Forked Codex transcripts can start with child metadata, then repeat
    # the parent header and its entire history, including user provenance.
    if path.parent.name == "subagents":
        return True
    with path.open("rb") as f:
        first = next((line for line in f if line.strip()), b"")
    try:
        row = json.loads(first)
    except ValueError:
        return False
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
