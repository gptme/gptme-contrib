"""One row per session for the five behavior counters, appended after each session.

Rows live in ``behavior-counters.jsonl`` next to ``session-records.jsonl``, keyed
on ``session_id`` and only ever appended, the way :mod:`grade_history` keeps
grades. Every counter value carries its version. The newest row per
``(session_id)`` is the current one; a row that repeats it is not written again.

A monitoring controller and its worker share one transcript. Both have a record,
so :func:`one_per_session` drops the controller's row when the reader asks for
counts: the pair is counted once, on the worker.
"""

from __future__ import annotations

import json
import logging
import os
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any

from .behavior_counters import VERSIONS, BehaviorCounts, BehaviorSettings, count_transcript
from .session_rows import dedupe_monitoring_pairs

if TYPE_CHECKING:
    from .record import SessionRecord

logger = logging.getLogger(__name__)

BEHAVIOR_FILE = "behavior-counters.jsonl"
_COUNTERS = ("slow_searches", "minutes_left", "blocked_waiting", "failed_calls", "auto_compaction")


@dataclass
class BehaviorRow:
    session_id: str
    harness: str | None
    model: str | None
    reasoning_effort: str | None
    counters: dict[str, Any]
    at: str = ""
    versions: dict[str, str] = field(default_factory=dict)
    """Every definition the session was counted under, also of counters without a value."""

    def __post_init__(self) -> None:
        if not self.at:
            self.at = datetime.now(timezone.utc).isoformat()

    @classmethod
    def build(cls, record: SessionRecord, counts: BehaviorCounts) -> BehaviorRow:
        """A row whose every counter value names its own version."""
        body = counts.to_dict()
        versions = body.pop("versions")
        counters = {
            name: None if body[name] is None else {**body[name], "version": versions[name]}
            for name in _COUNTERS
        }
        return cls(
            session_id=record.session_id,
            harness=record.harness,
            model=(record.served_model or record.model),
            reasoning_effort=record.reasoning_effort,
            counters=counters,
            versions=versions,
        )

    def to_row(self) -> dict[str, Any]:
        return {
            "session_id": self.session_id,
            "at": self.at,
            "harness": self.harness,
            "model": self.model,
            "reasoning_effort": self.reasoning_effort,
            "counters": self.counters,
            "versions": self.versions,
        }

    @classmethod
    def from_row(cls, row: dict[str, Any]) -> BehaviorRow | None:
        try:
            return cls(
                session_id=str(row["session_id"]),
                harness=row.get("harness"),
                model=row.get("model"),
                reasoning_effort=row.get("reasoning_effort"),
                counters=dict(row["counters"]),
                at=str(row.get("at") or ""),
                versions=dict(row.get("versions") or {}),
            )
        except (KeyError, TypeError, ValueError):
            return None


class BehaviorHistory:
    """Reader/writer for ``behavior-counters.jsonl``."""

    def __init__(self, sessions_dir: Path):
        self.path = Path(sessions_dir) / BEHAVIOR_FILE

    def load(self) -> list[BehaviorRow]:
        if not self.path.exists():
            return []
        rows: list[BehaviorRow] = []
        with open(self.path, encoding="utf-8", errors="replace") as f:
            for line in f:
                try:
                    raw = json.loads(line)
                except json.JSONDecodeError:
                    continue
                row = BehaviorRow.from_row(raw) if isinstance(raw, dict) else None
                if row is not None:
                    rows.append(row)
        return rows

    def current(self) -> dict[str, BehaviorRow]:
        """Newest row per session; ties go to the row written later."""
        out: dict[str, BehaviorRow] = {}
        for row in self.load():
            held = out.get(row.session_id)
            if held is None or row.at >= held.at:
                out[row.session_id] = row
        return out

    def append(self, rows: Iterable[BehaviorRow]) -> int:
        """Append rows; one that repeats the session's newest row is skipped."""
        have = self.current()
        new: list[BehaviorRow] = []
        for row in rows:
            held = have.get(row.session_id)
            if held is not None and held.counters == row.counters and held.versions == row.versions:
                continue
            have[row.session_id] = row
            new.append(row)
        self.add(new)
        return len(new)

    def add(self, rows: Iterable[BehaviorRow]) -> None:
        """Append rows without reading the history, which grows with every session.

        A repeated row does no harm: readers take the newest one.
        """
        lines = [json.dumps(row.to_row(), sort_keys=True) for row in rows]
        if not lines:
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(self.path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o644)
        try:
            torn = os.fstat(fd).st_size > 0 and not _ends_with_newline(self.path)
            os.write(fd, (("\n" if torn else "") + "\n".join(lines) + "\n").encode("utf-8"))
            os.fsync(fd)
        finally:
            os.close(fd)


def _ends_with_newline(path: Path) -> bool:
    with open(path, "rb") as f:
        f.seek(-1, os.SEEK_END)
        return f.read(1) == b"\n"


def recorded_path(record: SessionRecord) -> Path | None:
    """The transcript where the record says it is, if it is still there."""
    if not record.trajectory_path:
        return None
    path = Path(record.trajectory_path).expanduser()
    return path if path.is_file() else None


def count_record(
    record: SessionRecord,
    settings: BehaviorSettings | None = None,
    locate: Callable[[SessionRecord], Path | None] = recorded_path,
) -> BehaviorRow | None:
    """Count a record's transcript. ``None`` when it has none to read.

    An agent that moves old transcripts elsewhere passes its own ``locate``.
    """
    path = locate(record)
    if path is None:
        return None
    try:
        counts = count_transcript(
            path, record.harness or "unknown", settings=settings, fallback_end=record.end_time
        )
    except Exception as exc:  # a broken transcript must not fail the session hook
        logger.warning("behavior counters not written for %s: %s", record.session_id, exc)
        return None
    return BehaviorRow.build(record, counts)


def one_per_session(rows: Iterable[BehaviorRow], raw_records: Iterable[dict]) -> list[BehaviorRow]:
    """Drop the row of each monitoring controller whose worker's row is present.

    ``raw_records`` are rows of ``session-records.jsonl`` as dicts: the role and
    the child ids are not record fields, only keys of the stored row.
    """
    rows = list(rows)
    present = {r.session_id for r in rows}
    meta = [r for r in raw_records if r.get("session_id") in present]
    kept = {m["session_id"] for m in dedupe_monitoring_pairs(meta, keep="worker")}
    known = {m["session_id"] for m in meta}
    return [r for r in rows if r.session_id in kept or r.session_id not in known]


def backfill(
    records: Iterable[SessionRecord],
    history: BehaviorHistory,
    settings: BehaviorSettings | None = None,
    locate: Callable[[SessionRecord], Path | None] = recorded_path,
) -> tuple[int, int]:
    """Count every record without a row, or with one from an older counter version.

    Returns ``(written, no_transcript)``.
    """
    have = history.current()
    rows: list[BehaviorRow] = []
    missing = 0
    for record in records:
        held = have.get(record.session_id)
        if held is not None and held.versions == VERSIONS:
            continue
        row = count_record(record, settings, locate)
        if row is None:
            missing += 1
        else:
            rows.append(row)
    return history.append(rows), missing
