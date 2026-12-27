"""Optional local ActivityWatch evidence. Focus alone cannot establish authorship."""

from __future__ import annotations

import json
import math
import sqlite3
from bisect import bisect_right
from collections import Counter, defaultdict
from collections.abc import Iterable, Iterator
from contextlib import closing
from datetime import datetime
from pathlib import Path

_TERMINALS = {
    "alacritty",
    "com.mitchellh.ghostty",
    "foot",
    "ghostty",
    "gnome-terminal",
    "gnome-terminal-server",
    "iterm",
    "iterm2",
    "kitty",
    "konsole",
    "terminal",
    "terminal.app",
    "warp",
    "wezterm",
    "wezterm-gui",
    "windows terminal",
    "windowsterminal.exe",
    "xterm",
}
_AF = "afkstatus"
_WIN = "currentwindow"
_Event = tuple[str, str, float, str]


def _time(value: str | None) -> float | None:
    if not isinstance(value, str):
        return None
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return dt.timestamp() if dt.tzinfo else None
    except (ValueError, OverflowError):
        return None


def _host(hosts: set[str], host: str | None) -> str:
    if host and host in hosts:
        return host
    if not host and len(hosts) == 1:
        return next(iter(hosts))
    raise ValueError("Select one ActivityWatch hostname with both window and AFK buckets")


def _export(path: Path, host: str | None) -> Iterator[_Event]:
    buckets = list(json.loads(path.read_text(encoding="utf-8"))["buckets"].values())

    def hosts(kind: str) -> set[str]:
        return {b["hostname"] for b in buckets if b.get("type") == kind and b.get("hostname")}

    selected = _host(hosts(_AF) & hosts(_WIN), host)
    for b in buckets:
        if b.get("hostname") != selected or b.get("type") not in (_AF, _WIN):
            continue
        key = "app" if b["type"] == _WIN else "status"
        for e in b["events"]:
            yield b["type"], e["timestamp"], e["duration"], e["data"].get(key, "")


def _database(path: Path, host: str | None, since: str | None) -> Iterator[_Event]:
    # Python aw-server v2. Select only AFK status and app, never window titles.
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        hosts = db.execute("""SELECT hostname FROM bucketmodel
            WHERE type IN ('currentwindow','afkstatus') GROUP BY hostname
            HAVING count(DISTINCT type)=2""")
        selected = _host({name for (name,) in hosts if name}, host)
        start = _time(since)
        params = (selected,) if start is None else (selected, start)
        query = """SELECT b.type, e.timestamp, e.duration,
            json_extract(e.datastr, CASE b.type WHEN 'currentwindow' THEN '$.app' ELSE '$.status' END)
            FROM bucketmodel b JOIN eventmodel e ON e.bucket_id=b.key
            WHERE b.hostname=? AND b.type IN ('currentwindow','afkstatus')"""
        if start is not None:
            query += " AND (julianday(e.timestamp)-2440587.5)*86400 + e.duration >= ?"
        yield from db.execute(query, params)


def _state(count: Counter[str]) -> str:
    if count["afk"] and not count["not-afk"]:
        return "afk"
    if count["not-afk"] and not count["afk"]:
        if count["terminal"] and not count["other"]:
            return "active-terminal"
        if count["other"] and not count["terminal"]:
            return "active-other"
    return "unknown"


class Attention:
    """Same-host half-open intervals. Overlaps count once, conflicting data stays unknown."""

    @classmethod
    def from_file(cls, path: Path, host: str | None = None, since: str | None = None) -> Attention:
        try:
            events = (
                _export(path, host)
                if path.suffix.lower() == ".json"
                else _database(path, host, since)
            )
            return cls(events)
        except (KeyError, AttributeError, TypeError, json.JSONDecodeError, sqlite3.Error) as e:
            raise ValueError(
                "Expected an ActivityWatch JSON export or readable Python aw-server v2 database"
            ) from e

    def __init__(self, events: Iterable[_Event]):
        changes: dict[float, Counter[str]] = defaultdict(Counter)
        for kind, stamp, duration, value in events:
            start = _time(stamp)
            if (
                start is None
                or not isinstance(duration, (int, float))
                or not math.isfinite(duration)
                or duration <= 0
                or not isinstance(value, str)
                or not value
            ):
                continue
            if kind == _WIN:
                key = "terminal" if value.casefold() in _TERMINALS else "other"
            elif kind == _AF and value in ("afk", "not-afk"):
                key = value
            else:
                continue
            changes[start][key] += 1
            changes[start + duration][key] -= 1
        self.times = sorted(changes)
        self.states: list[str] = []
        current: Counter[str] = Counter()
        for t in self.times:
            current.update(changes[t])
            self.states.append(_state(current))

    def match(self, timestamp: str | None) -> str:
        value = _time(timestamp)
        if value is None:
            return "unknown"
        i = bisect_right(self.times, value) - 1
        return self.states[i] if i >= 0 else "unknown"

    def active_seconds(self, start_iso: str, end_iso: str) -> float | None:
        """Observed terminal-active seconds. Missing segments contribute no time."""
        start, end = _time(start_iso), _time(end_iso)
        if start is None or end is None or start >= end:
            return None
        total = 0.0
        covered = False
        for i in range(max(0, bisect_right(self.times, start) - 1), len(self.times) - 1):
            if self.times[i] >= end:
                break
            if self.states[i] != "unknown":
                covered = True
            if self.states[i] == "active-terminal":
                total += min(end, self.times[i + 1]) - max(start, self.times[i])
        return total if covered else None
