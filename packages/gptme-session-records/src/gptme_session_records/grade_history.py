"""Append-only history of every grade and outcome a grader computed.

A session record holds one current value per dimension and says nothing about
what produced it. This module keeps the rest: one row per computed value, with
the producer (extractor or judge), its version, the model if any, the time, and
the revision of the transcript it read.

Rows live in ``grade-history.jsonl`` next to ``session-records.jsonl`` and are
only ever appended. The newest row per ``(session_id, dimension)`` is the
*current* one: the newest value a grader computed. Readers of the record
fields keep working unchanged. A value set by hand (``annotate``) or merged in
from a concurrent writer is not a grader's verdict and is not a row, so the
record can differ from the current row after one.

Values that predate the history are not guessed: :func:`with_unknown` marks
them ``version: "unknown"``.
"""

from __future__ import annotations

import hashlib
import json
import os
from collections import defaultdict
from collections.abc import Iterable
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from functools import lru_cache
from pathlib import Path
from typing import Any

GRADE_HISTORY_FILE = "grade-history.jsonl"
UNKNOWN_VERSION = "unknown"

KIND_EXTRACTOR = "extractor"
KIND_JUDGE = "judge"
KIND_UNKNOWN = "unknown"  # a stored value whose producer is not known

DIM_OUTCOME = "outcome"
DIM_PRODUCTIVITY = "productivity"
DIM_ALIGNMENT = "alignment"
# The extractor's grade from the transcript alone. The stored productivity can
# also use evidence the transcript lacks (commit ownership, bookkeeping paths),
# so a later re-extraction is comparable with this, not with that. History
# only: no record field holds it.
DIM_TRANSCRIPT_GRADE = "transcript_grade"

# Process-level outcomes that trajectory extraction cannot reconstruct.
# post_session() sets these from exit_code / policy checks, which outrank
# the extractor's binary productive/noop mapping.
PROCESS_OUTCOMES = frozenset({"failed", "violated_policy"})


@lru_cache(maxsize=1)
def extractor_version() -> str:
    """Version of the signal extractor behind outcomes and productivity grades.

    A hash of ``signals.py``, built the way ``JUDGE_VERSION`` is. Any edit to
    that file changes it, including edits that do not change a grade: a false
    "changed" is safe, a missed change is not.
    """
    from . import signals

    source = Path(signals.__file__).read_bytes()
    return f"signals-{hashlib.sha256(source).hexdigest()[:12]}"


def judge_version() -> str:
    from .judge import JUDGE_VERSION

    return JUDGE_VERSION


@dataclass
class GradeEvent:
    """One computed grade or outcome."""

    session_id: str
    dimension: str
    value: float | str
    producer_kind: str
    producer_version: str = UNKNOWN_VERSION
    model: str | None = None
    at: str = ""
    transcript_revision: str | None = None
    # Value the record held before this one, when the history has none yet.
    # Written as an "unknown version" row so an overwrite never loses it.
    prior: float | str | None = None

    def __post_init__(self) -> None:
        if not self.at:
            self.at = datetime.now(timezone.utc).isoformat()

    def to_row(self) -> dict[str, Any]:
        row = asdict(self)
        row.pop("prior")
        return row

    @classmethod
    def from_row(cls, row: dict[str, Any]) -> GradeEvent | None:
        try:
            return cls(
                session_id=str(row["session_id"]),
                dimension=str(row["dimension"]),
                value=row["value"],
                producer_kind=str(row.get("producer_kind") or "unknown"),
                producer_version=str(row.get("producer_version") or UNKNOWN_VERSION),
                model=row.get("model"),
                at=str(row.get("at") or ""),
                transcript_revision=row.get("transcript_revision"),
            )
        except (KeyError, TypeError):
            return None


def _ends_with_newline(path: Path) -> bool:
    with open(path, "rb") as f:
        f.seek(-1, os.SEEK_END)
        return f.read(1) == b"\n"


class GradeHistory:
    """Reader/writer for ``grade-history.jsonl``."""

    def __init__(self, sessions_dir: Path):
        self.path = Path(sessions_dir) / GRADE_HISTORY_FILE

    def load(self) -> list[GradeEvent]:
        if not self.path.exists():
            return []
        events: list[GradeEvent] = []
        with open(self.path, encoding="utf-8", errors="replace") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    row = json.loads(line)
                except json.JSONDecodeError:
                    continue
                event = GradeEvent.from_row(row) if isinstance(row, dict) else None
                if event is not None:
                    events.append(event)
        return events

    def append(self, events: Iterable[GradeEvent]) -> int:
        """Append ``events``; return how many rows were written.

        A value that repeats the newest row for the same session, dimension,
        version, model and transcript revision is not written again, so re-running a grader over
        an unchanged transcript adds nothing.
        """
        pending = list(events)
        if not pending:
            return 0
        existing: dict[tuple[str, str], list[GradeEvent]] = defaultdict(list)
        for old in self.load():
            existing[(old.session_id, old.dimension)].append(old)

        lines: list[str] = []
        for event in pending:
            seen = existing[(event.session_id, event.dimension)]
            if not seen and event.prior is not None and event.prior != UNKNOWN_VERSION:
                before = GradeEvent(
                    session_id=event.session_id,
                    dimension=event.dimension,
                    value=event.prior,
                    producer_kind=(
                        KIND_UNKNOWN if event.dimension == DIM_PRODUCTIVITY else event.producer_kind
                    ),
                    at="1970-01-01T00:00:00+00:00",
                )
                seen.append(before)
                lines.append(json.dumps(before.to_row(), sort_keys=True))
            # Only the newest row counts: A, B, A is a real sequence (a judge
            # is not deterministic), and dropping the second A would leave
            # ``current()`` on B while the record holds A.
            newest = max(enumerate(seen), key=lambda ie: (ie[1].at, ie[0]))[1] if seen else None
            if (
                newest is not None
                and newest.producer_version == event.producer_version
                and newest.producer_kind == event.producer_kind
                and newest.model == event.model
                and newest.value == event.value
                and newest.transcript_revision == event.transcript_revision
            ):
                continue
            seen.append(event)
            lines.append(json.dumps(event.to_row(), sort_keys=True))
        if not lines:
            return 0
        self.path.parent.mkdir(parents=True, exist_ok=True)
        # One write per batch on an O_APPEND descriptor: concurrent writers
        # cannot interleave inside a row.
        fd = os.open(self.path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o644)
        try:
            # A crash can leave a partial last line; start on a fresh line so
            # the new rows are not glued onto it and lost with it.
            torn = os.fstat(fd).st_size > 0 and not _ends_with_newline(self.path)
            os.write(fd, (("\n" if torn else "") + "\n".join(lines) + "\n").encode("utf-8"))
            os.fsync(fd)
        finally:
            os.close(fd)
        return len(lines)


def current(events: Iterable[GradeEvent]) -> dict[tuple[str, str], GradeEvent]:
    """The current row per ``(session_id, dimension)``: the newest by ``at``.

    Ties go to the row written later, so file order is the tiebreaker.
    """
    out: dict[tuple[str, str], GradeEvent] = {}
    for event in events:
        key = (event.session_id, event.dimension)
        held = out.get(key)
        if held is None or event.at >= held.at:
            out[key] = event
    return out


def with_unknown(events: list[GradeEvent], records: Iterable[Any]) -> list[GradeEvent]:
    """Add an ``unknown``-version row for each record value the history lacks.

    Nothing is written: this is a read-side view of grades from before the
    history existed.
    """
    have = {(e.session_id, e.dimension) for e in events}
    extra: list[GradeEvent] = []
    for rec in records:
        fields: list[tuple[str, Any, str]] = [
            (
                DIM_OUTCOME,
                rec.outcome if rec.outcome != "unknown" else None,
                # An operator's or a process's outcome is not the extractor's.
                KIND_UNKNOWN
                if DIM_OUTCOME in rec.annotated_fields or rec.outcome in PROCESS_OUTCOMES
                else KIND_EXTRACTOR,
            ),
            (
                DIM_PRODUCTIVITY,
                rec.grades.get(DIM_PRODUCTIVITY, rec.trajectory_grade),
                KIND_UNKNOWN,
            ),
            (DIM_ALIGNMENT, rec.grades.get(DIM_ALIGNMENT, rec.llm_judge_score), KIND_JUDGE),
        ]
        for dimension, value, kind in fields:
            if value is None or (rec.session_id, dimension) in have:
                continue
            extra.append(
                GradeEvent(
                    session_id=rec.session_id,
                    dimension=dimension,
                    value=value,
                    producer_kind=kind,
                    model=rec.llm_judge_model if kind == KIND_JUDGE else None,
                    at=rec.timestamp or "1970-01-01T00:00:00+00:00",
                )
            )
    return events + extra


def _latest_by_version(
    events: Iterable[GradeEvent], dimension: str
) -> dict[str, dict[str, GradeEvent]]:
    """``{session_id: {version: newest event}}`` for one dimension."""
    out: dict[str, dict[str, GradeEvent]] = defaultdict(dict)
    for event in events:
        if event.dimension != dimension:
            continue
        held = out[event.session_id].get(event.producer_version)
        if held is None or event.at >= held.at:
            out[event.session_id][event.producer_version] = event
    return out


@dataclass
class VersionDiff:
    dimension: str
    from_version: str
    to_version: str
    compared: int
    changed: int
    mean_delta: float | None
    mean_abs_delta: float | None
    transitions: dict[str, int]


def diff_versions(
    events: Iterable[GradeEvent], dimension: str, from_version: str, to_version: str
) -> VersionDiff:
    """Compare two versions on the sessions that both graded, the older one first."""
    deltas: list[float] = []
    transitions: dict[str, int] = defaultdict(int)
    compared = changed = 0
    for versions in _latest_by_version(events, dimension).values():
        old, new = versions.get(from_version), versions.get(to_version)
        if old is None or new is None:
            continue
        if old.at > new.at:
            continue  # the older version ran last: not an upgrade
        compared += 1
        if old.value != new.value:
            changed += 1
            if isinstance(old.value, str) or isinstance(new.value, str):
                transitions[f"{old.value} -> {new.value}"] += 1
        if isinstance(old.value, (int, float)) and isinstance(new.value, (int, float)):
            deltas.append(float(new.value) - float(old.value))
    return VersionDiff(
        dimension=dimension,
        from_version=from_version,
        to_version=to_version,
        compared=compared,
        changed=changed,
        mean_delta=sum(deltas) / len(deltas) if deltas else None,
        mean_abs_delta=sum(abs(d) for d in deltas) / len(deltas) if deltas else None,
        transitions=dict(transitions),
    )


def version_counts(events: Iterable[GradeEvent]) -> dict[tuple[str, str], int]:
    """Count current rows per ``(dimension, version)``."""
    counts: dict[tuple[str, str], int] = defaultdict(int)
    for event in current(events).values():
        counts[(event.dimension, event.producer_version)] += 1
    return dict(counts)


def mixed_versions_note(events: Iterable[GradeEvent], dimension: str) -> str | None:
    """A one-line warning when the current rows of ``dimension`` span versions."""
    counts = {
        version: n for (dim, version), n in version_counts(events).items() if dim == dimension
    }
    if len(counts) <= 1:
        return None
    parts = ", ".join(f"{v} ({n})" for v, n in sorted(counts.items()))
    return f"mixes {len(counts)} {dimension} grader versions: {parts}"


def averaged_grades_note(
    events: Iterable[GradeEvent], graded: Iterable[tuple[str, str]]
) -> str | None:
    """A one-line warning when an average takes in more than one grader.

    ``graded`` holds the ``(session_id, dimension)`` pair each averaged value
    came from. The judge's alignment and the extractor's productivity are
    different measures, so they count as different graders, as do two versions
    of one grader. ``None`` when every averaged value has the same producer.
    """
    held = current(events)
    counts: dict[str, int] = defaultdict(int)
    for key in graded:
        event = held.get(key)
        version = event.producer_version if event else UNKNOWN_VERSION
        counts[f"{key[1]} {version}"] += 1
    if len(counts) <= 1:
        return None
    parts = ", ".join(f"{label} ({n})" for label, n in sorted(counts.items()))
    return f"averages {len(counts)} graders: {parts}"


def select_version(events: Iterable[GradeEvent], version: str) -> list[GradeEvent]:
    """Rows produced by one version only."""
    return [e for e in events if e.producer_version == version]
