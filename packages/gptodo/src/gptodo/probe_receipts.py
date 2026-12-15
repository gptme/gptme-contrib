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
    last_ts: datetime | None = None
    try:
        # A concurrent writer can leave a partial multibyte sequence; replace
        # undecodable bytes so the read never aborts `gptodo show` with
        # UnicodeDecodeError. Replaced bytes can still form valid JSON, so a
        # record is only accepted when its timestamp parses.
        with history.open(encoding="utf-8", errors="replace") as fh:
            for line in fh:
                try:
                    rec = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if not (isinstance(rec, dict) and rec.get("task_id") == task_name):
                    continue
                # Validate the timestamp before accepting the row: an unusable
                # `ts` on the newest receipt must not hide an earlier readable
                # one (that is the "the probe never ran" symptom this row fixes).
                try:
                    ts = datetime.fromisoformat(str(rec.get("ts", "")).replace("Z", "+00:00"))
                except ValueError:
                    continue
                if ts.tzinfo is None:
                    ts = ts.replace(tzinfo=timezone.utc)
                last, last_ts = rec, ts
    except OSError:
        return None
    if last is None or last_ts is None:
        return None
    ts = last_ts
    minutes = max(int((datetime.now(timezone.utc) - ts).total_seconds() // 60), 0)
    age = f"{minutes}m" if minutes < 120 else f"{minutes // 60}h"
    exit_code = last.get("exit_code")
    if last.get("result"):
        result = last["result"]
    elif exit_code is not None:
        result = "pass" if exit_code == 0 else "fail"
    else:
        # A receipt that recorded neither result nor exit code must not be
        # rendered to readers as a failure.
        result = "unknown"
    source = last.get("source") or "shell"
    exit_suffix = f", exit {exit_code}" if exit_code is not None else ""
    return f"{age} ago: {result} ({source}{exit_suffix})"
