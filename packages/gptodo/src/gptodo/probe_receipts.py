"""Wait-sweep probe receipts, read for ``gptodo show``."""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


def last_probe_check(repo_root: Path, task_name: str) -> str | None:
    """Latest wait-sweep probe receipt for a task, from ``state/probe-history.jsonl``.

    Workspaces whose wait sweep records probe evaluations there get a
    "Last probe" row (when, result, source); others see nothing.
    """
    history = repo_root / "state" / "probe-history.jsonl"
    if not history.is_file():
        return None
    last: dict[str, Any] | None = None
    try:
        with history.open(encoding="utf-8") as fh:
            for line in fh:
                if f'"{task_name}"' not in line:
                    continue
                try:
                    rec = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if isinstance(rec, dict) and rec.get("task_id") == task_name:
                    last = rec
    except OSError:
        return None
    if last is None:
        return None
    try:
        ts = datetime.fromisoformat(str(last.get("ts", "")).replace("Z", "+00:00"))
    except ValueError:
        return None
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=timezone.utc)
    minutes = max(int((datetime.now(timezone.utc) - ts).total_seconds() // 60), 0)
    age = f"{minutes}m" if minutes < 120 else f"{minutes // 60}h"
    exit_code = last.get("exit_code")
    result = last.get("result") or ("pass" if exit_code == 0 else "fail")
    source = last.get("source") or "shell"
    return f"{age} ago: {result} ({source}, exit {exit_code})"
